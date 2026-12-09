"""HTTP server and API gateway for the Autonomous Research Assistant (ARA)."""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import signal
import socket
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.agent import ResearchJobManager, analyze_objective_clarity
from app.config import ROOT_DIR, Settings, load_settings
from app.gemini_client import GeminiClient, GeminiError
from app.security import (
    AuthError,
    AuthenticatedUser,
    SecurityValidationError,
    validate_clarifications,
    validate_research_objective,
    verify_firebase_id_token,
)

STATIC_ROOT = ROOT_DIR.resolve()
PID_FILE = ROOT_DIR / ".ara_server.pid"
ALLOWED_STATIC_PREFIXES = ("css/", "js/")
ALLOWED_ROOT_FILES = {"index.html", "favicon.svg"}
MAX_BODY_BYTES = 64_000

JOB_ROUTE_RE = re.compile(r"^/api/research/(res_[a-f0-9]+)$")
JOB_STREAM_RE = re.compile(r"^/api/research/(res_[a-f0-9]+)/stream$")


class ARAThreadingHTTPServer(ThreadingHTTPServer):
    """HTTP server with daemon request threads and cooperative SSE shutdown."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        shutdown_event: threading.Event | None = None,
    ) -> None:
        self.shutdown_event = shutdown_event or threading.Event()
        super().__init__(server_address, RequestHandlerClass)


@dataclass
class AppState:
    """Shared server dependencies (supports test injection)."""

    settings: Settings
    job_manager: ResearchJobManager
    token_verifier: Callable[[str, Settings], AuthenticatedUser]
    gemini_factory: Callable[[Settings], GeminiClient]


def create_app_state(
    settings: Settings | None = None,
    token_verifier: Callable[[str, Settings], AuthenticatedUser] | None = None,
    gemini_factory: Callable[[Settings], GeminiClient] | None = None,
    tool_overrides: dict[str, Callable[..., dict[str, Any]]] | None = None,
) -> AppState:
    """Create wired application state for production or tests."""
    resolved = settings or load_settings()
    return AppState(
        settings=resolved,
        job_manager=ResearchJobManager(resolved, tool_overrides=tool_overrides),
        token_verifier=token_verifier or verify_firebase_id_token,
        gemini_factory=gemini_factory or GeminiClient,
    )


def _safe_static_path(url_path: str) -> Path | None:
    rel = url_path.lstrip("/") or "index.html"
    if rel not in ALLOWED_ROOT_FILES and not rel.startswith(ALLOWED_STATIC_PREFIXES):
        return None
    candidate = (STATIC_ROOT / rel).resolve()
    try:
        candidate.relative_to(STATIC_ROOT)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def make_handler(state: AppState) -> type[BaseHTTPRequestHandler]:
    """Bind AppState onto a request handler class."""

    class ARARequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Concise structured console logging without leaking sensitive headers.
            print(f"[ARA] {self.address_string()} - {format % args}")

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Cache-Control", "no-store")

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length")
            if not length_hdr:
                raise SecurityValidationError("Request body is required.")
            try:
                content_length = int(length_hdr)
            except ValueError as exc:
                raise SecurityValidationError("Invalid Content-Length header.") from exc
            if content_length <= 0 or content_length > MAX_BODY_BYTES:
                raise SecurityValidationError("Request body size out of allowed bounds.")

            raw = self.rfile.read(content_length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise SecurityValidationError("Request body must be valid JSON.") from exc
            if not isinstance(data, dict):
                raise SecurityValidationError("JSON body must be an object.")
            return data

        def _authenticate(self) -> AuthenticatedUser:
            auth_header = self.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                raise AuthError("Authentication required. Provide Bearer token.", status_code=401)
            token = auth_header[7:].strip()
            return state.token_verifier(token, state.settings)

        def _serve_static(self, path: str) -> None:
            file_path = _safe_static_path(path)
            if file_path is None:
                # SPA fallback for top-level routes without file extension
                if "." not in Path(path).name:
                    file_path = _safe_static_path("/index.html")
                if file_path is None:
                    self._send_json(404, {"error": "Resource not found."})
                    return

            mime_type, _ = mimetypes.guess_type(str(file_path))
            if file_path.suffix == ".js":
                mime_type = "application/javascript; charset=utf-8"
            elif file_path.suffix == ".css":
                mime_type = "text/css; charset=utf-8"
            elif file_path.suffix == ".html":
                mime_type = "text/html; charset=utf-8"
            elif file_path.suffix == ".svg":
                mime_type = "image/svg+xml"
            content = file_path.read_bytes()

            self.send_response(200)
            self.send_header("Content-Type", mime_type or "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.end_headers()
            self.wfile.write(content)

        def _stream_job_events(self, job_id: str, user: AuthenticatedUser) -> None:
            q = state.job_manager.subscribe(job_id, user.uid)
            if q is None:
                self._send_json(404, {"error": "Research session not found."})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.close_connection = True
            self._send_security_headers()
            self.end_headers()

            shutdown_event: threading.Event = getattr(
                self.server, "shutdown_event", threading.Event()
            )
            idle_ticks = 0
            try:
                while not shutdown_event.is_set():
                    try:
                        event = q.get(timeout=1.0)
                        idle_ticks = 0
                    except queue.Empty:
                        idle_ticks += 1
                        if idle_ticks >= 15:
                            idle_ticks = 0
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                        continue

                    if event is None:
                        self.wfile.write(b"event: end\ndata: {}\n\n")
                        self.wfile.flush()
                        break

                    payload = json.dumps(event).encode("utf-8")
                    self.wfile.write(b"data: " + payload + b"\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                state.job_manager.unsubscribe(job_id, q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "geminiConfigured": state.settings.gemini_configured,
                        "firebaseConfigured": state.settings.firebase_configured,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
                return

            if path == "/api/public-config":
                self._send_json(200, state.settings.public_config())
                return

            stream_match = JOB_STREAM_RE.match(path)
            if stream_match:
                try:
                    user = self._authenticate()
                except AuthError as exc:
                    self._send_json(exc.status_code, {"error": str(exc)})
                    return
                self._stream_job_events(stream_match.group(1), user)
                return

            job_match = JOB_ROUTE_RE.match(path)
            if job_match:
                try:
                    user = self._authenticate()
                except AuthError as exc:
                    self._send_json(exc.status_code, {"error": str(exc)})
                    return
                job = state.job_manager.get_job(job_match.group(1), user.uid)
                if job is None:
                    self._send_json(404, {"error": "Research session not found."})
                    return
                self._send_json(200, {"job": job})
                return

            if path.startswith("/api/"):
                self._send_json(404, {"error": "API endpoint not found."})
                return

            self._serve_static(path)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path not in {"/api/research/analyze", "/api/research/start"}:
                self._send_json(404, {"error": "API endpoint not found."})
                return

            try:
                user = self._authenticate()
                body = self._read_json_body()
                objective = validate_research_objective(body.get("objective", ""))

                if path == "/api/research/analyze":
                    gemini = state.gemini_factory(state.settings)
                    result = analyze_objective_clarity(objective, gemini)
                    self._send_json(200, result)
                    return

                clarifications = validate_clarifications(body.get("clarifications"))
                gemini = state.gemini_factory(state.settings)
                if not gemini.configured:
                    raise GeminiError(
                        "GEMINI_API_KEY is not configured. Add it to .env on the server.",
                        status_code=503,
                    )
                job = state.job_manager.create_job(
                    user_id=user.uid,
                    objective=objective,
                    clarifications=clarifications,
                    gemini_client=gemini,
                    background=True,
                )
                self._send_json(202, {"jobId": job["jobId"], "job": job})
            except AuthError as exc:
                self._send_json(exc.status_code, {"error": str(exc)})
            except SecurityValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except GeminiError as exc:
                self._send_json(exc.status_code, {"error": str(exc)})

    return ARARequestHandler


def create_server(
    state: AppState | None = None,
    shutdown_event: threading.Event | None = None,
) -> ARAThreadingHTTPServer:
    """Instantiate the ARAThreadingHTTPServer bound to configured host and port."""
    app_state = state or create_app_state()
    handler_cls = make_handler(app_state)
    return ARAThreadingHTTPServer(
        (app_state.settings.host, app_state.settings.port),
        handler_cls,
        shutdown_event=shutdown_event,
    )


def _is_port_accepting_connections(host: str, port: int) -> bool:
    """Check whether a local socket is already listening on the configured port."""
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    try:
        with socket.create_connection((probe_host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _read_pid_file(pid_path: Path) -> int | None:
    try:
        return int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _write_pid_file(pid_path: Path) -> None:
    pid_path.write_text(str(os.getpid()), encoding="utf-8")


def _remove_pid_file(pid_path: Path) -> None:
    if _read_pid_file(pid_path) == os.getpid():
        try:
            pid_path.unlink()
        except OSError:
            pass


def stop_running_server(pid_path: Path = PID_FILE) -> int:
    """Stop the tracked ARA server process using its PID file without touching other processes."""
    pid = _read_pid_file(pid_path)
    if pid is None:
        print("No tracked ARA server PID file found.")
        return 0
    if pid == os.getpid():
        return 0

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"Tracked ARA server (PID {pid}) is no longer running. Cleaning stale PID file.")
    except OSError as exc:
        print(f"Unable to stop ARA server (PID {pid}): {exc}", file=sys.stderr)
        return 1

    try:
        pid_path.unlink()
    except OSError:
        pass
    print(f"Stopped ARA server (PID {pid}).")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--stop" in args:
        return stop_running_server()

    app_state = create_app_state()
    host = app_state.settings.host
    port = app_state.settings.port

    if port > 0 and _is_port_accepting_connections(host, port):
        existing_pid = _read_pid_file(PID_FILE)
        pid_note = f" (PID {existing_pid})" if existing_pid else ""
        print(
            f"ARA server is already running on http://{host}:{port}{pid_note}. "
            "Skipping duplicate launch.",
            file=sys.stderr,
        )
        return 1

    shutdown_event = threading.Event()
    try:
        server = create_server(app_state, shutdown_event=shutdown_event)
    except OSError as exc:
        print(
            f"Unable to start ARA server on {host}:{port}: {exc}",
            file=sys.stderr,
        )
        return 1

    _write_pid_file(PID_FILE)

    def _request_shutdown(signum: int, _frame: Any) -> None:
        if not shutdown_event.is_set():
            shutdown_event.set()
            print(f"\nReceived signal {signum}; shutting down ARA server...")
            threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, _request_shutdown)

    print(
        f"Autonomous Research Assistant listening on http://{host}:{port} (PID {os.getpid()})"
    )
    print(
        f"Config status -> Firebase: {app_state.settings.firebase_configured}, "
        f"Gemini: {app_state.settings.gemini_configured}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        shutdown_event.set()
        print("\nShutting down server...")
    finally:
        shutdown_event.set()
        server.server_close()
        _remove_pid_file(PID_FILE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
