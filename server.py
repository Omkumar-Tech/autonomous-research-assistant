"""HTTP server, WSGI Vercel entrypoint, and API gateway for Autonomous Research Assistant (ARA)."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import queue
import re
import signal
import socket
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from app.agent import (
    JobCapacityError,
    ResearchJobManager,
    StreamCapacityError,
    analyze_objective_clarity,
)
from app.config import ROOT_DIR, Settings, load_settings
from app.gemini_client import GeminiClient, GeminiError
from app.security import (
    SESSION_COOKIE_NAME,
    SecurityValidationError,
    SlidingWindowRateLimiter,
    extract_client_ip,
    generate_client_id,
    generate_job_token,
    hash_job_token,
    is_same_origin,
    sanitize_error_message,
    sign_client_id,
    validate_clarifications,
    validate_research_objective,
    verify_signed_client_cookie,
)

STATIC_ROOT = ROOT_DIR.resolve()
PID_FILE = ROOT_DIR / ".ara_server.pid"
ALLOWED_STATIC_PREFIXES = ("css/", "js/")
ALLOWED_ROOT_FILES = {"index.html", "favicon.svg"}
MAX_BODY_BYTES = 64_000

JOB_ROUTE_RE = re.compile(r"^/api/research/(res_[a-f0-9]+)$")
JOB_STREAM_RE = re.compile(r"^/api/research/(res_[a-f0-9]+)/stream$")
JOB_CANCEL_RE = re.compile(r"^/api/research/(res_[a-f0-9]+)/cancel$")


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
    gemini_factory: Callable[[Settings], GeminiClient]
    rate_limiter: SlidingWindowRateLimiter = field(
        default_factory=lambda: SlidingWindowRateLimiter(max_requests=20, window_seconds=60.0)
    )
    ip_rate_limiter: SlidingWindowRateLimiter = field(
        default_factory=lambda: SlidingWindowRateLimiter(max_requests=60, window_seconds=60.0)
    )


def create_app_state(
    settings: Settings | None = None,
    gemini_factory: Callable[[Settings], GeminiClient] | None = None,
    tool_overrides: dict[str, Callable[..., dict[str, Any]]] | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    ip_rate_limiter: SlidingWindowRateLimiter | None = None,
) -> AppState:
    """Create wired application state for production or tests."""
    resolved = settings or load_settings()
    limiter = rate_limiter or SlidingWindowRateLimiter(
        max_requests=resolved.rate_limit_per_minute, window_seconds=60.0
    )
    ip_limiter = ip_rate_limiter or SlidingWindowRateLimiter(
        max_requests=max(limiter.max_requests * 3, limiter.max_requests),
        window_seconds=limiter.window_seconds,
    )
    return AppState(
        settings=resolved,
        job_manager=ResearchJobManager(resolved, tool_overrides=tool_overrides),
        gemini_factory=gemini_factory or GeminiClient,
        rate_limiter=limiter,
        ip_rate_limiter=ip_limiter,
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


def _security_headers() -> list[tuple[str, str]]:
    return [
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "strict-origin-when-cross-origin"),
        (
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'self'",
        ),
    ]


def _json_response(
    status_code: int,
    payload: dict[str, Any],
    extra_headers: list[tuple[str, str]] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        *_security_headers(),
        *(extra_headers or []),
    ]
    return status_code, headers, body


def _parse_json_bytes(raw: bytes) -> dict[str, Any]:
    if not raw or len(raw) > MAX_BODY_BYTES:
        raise SecurityValidationError("Request body size out of allowed bounds.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SecurityValidationError("Request body must be valid JSON.") from exc
    if not isinstance(data, dict):
        raise SecurityValidationError("JSON body must be an object.")
    return data


def _build_session_cookie_header(client_id: str, settings: Settings) -> tuple[str, str]:
    signed = sign_client_id(client_id, settings.session_secret)
    parts = [f"{SESSION_COOKIE_NAME}={signed}", "HttpOnly", "SameSite=Lax", "Path=/"]
    if settings.is_production:
        parts.append("Secure")
    return ("Set-Cookie", "; ".join(parts))


def _static_response(
    path: str,
    *,
    if_none_match: str = "",
    extra_headers: list[tuple[str, str]] | None = None,
) -> tuple[int, list[tuple[str, str]], bytes]:
    file_path = _safe_static_path(path)
    if file_path is None:
        if "." not in Path(path).name:
            file_path = _safe_static_path("/index.html")
        if file_path is None:
            return _json_response(404, {"error": "Resource not found."})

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
    etag = f'W/"{hashlib.sha256(content).hexdigest()[:16]}"'
    cache_control = "no-cache" if file_path.suffix == ".html" else "public, max-age=300"

    if if_none_match and etag in if_none_match:
        headers = [
            ("ETag", etag),
            ("Cache-Control", cache_control),
            *_security_headers(),
            *(extra_headers or []),
        ]
        return 304, headers, b""

    headers = [
        ("Content-Type", mime_type or "application/octet-stream"),
        ("Content-Length", str(len(content))),
        ("ETag", etag),
        ("Cache-Control", cache_control),
        *_security_headers(),
        *(extra_headers or []),
    ]
    return 200, headers, content


def _production_config_error(settings: Settings) -> str | None:
    errors = settings.validate_production_config()
    return "; ".join(errors) if errors else None


def _check_post_rate_limit(
    state: AppState, *, client_id: str | None, client_ip: str, path: str, cost: int = 1
) -> tuple[bool, int]:
    """Enforce both per-session/anonymous limits and shared-NAT per-IP anti-rotation ceilings."""
    if client_id:
        allowed_sid, retry_sid = state.rate_limiter.allow(f"sid:{client_id}:{path}", cost=cost)
        if not allowed_sid:
            return False, retry_sid
    else:
        allowed_anon, retry_anon = state.rate_limiter.allow(
            f"anon:{client_ip}:{path}", cost=cost
        )
        if not allowed_anon:
            return False, retry_anon

    ip_scope = "/api/research/start" if path == "/api/research/start" else "api"
    allowed_ip, retry_ip = state.ip_rate_limiter.allow(
        f"ip:{client_ip}:{ip_scope}", cost=cost
    )
    if not allowed_ip:
        return False, retry_ip
    return True, 0


def dispatch_request(
    state: AppState,
    *,
    method: str,
    raw_path: str,
    headers_map: dict[str, str] | None = None,
    client_ip: str = "local",
    body_bytes: bytes = b"",
    serverless: bool = False,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Handle HTTP GET/POST routes for both WSGI (Vercel) and HTTPServer."""
    hdrs = {k.lower(): v for k, v in (headers_map or {}).items()}
    path = urlparse(raw_path).path
    upper_method = method.upper()
    resolved_ip = extract_client_ip(
        client_ip,
        hdrs.get("x-forwarded-for", ""),
        trust_proxy_headers=state.settings.trust_proxy_headers,
    )
    prod_error = _production_config_error(state.settings)

    cookie_hdr = hdrs.get("cookie", "")
    client_id = (
        verify_signed_client_cookie(cookie_hdr, state.settings.session_secret)
        if prod_error is None
        else None
    )
    job_token = hdrs.get("x-ara-job-token", "").strip()

    if upper_method == "GET":
        if path == "/api/health":
            if prod_error is not None:
                return _json_response(
                    503,
                    {
                        "status": "misconfigured",
                        "geminiConfigured": state.settings.gemini_configured,
                        "sessionSecurityConfigured": False,
                        "missingEnvVars": ["ARA_SESSION_SECRET"],
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
            return _json_response(
                200,
                {
                    "status": "ok",
                    "geminiConfigured": state.settings.gemini_configured,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
            )
        if path == "/api/public-config":
            extra: list[tuple[str, str]] = []
            if client_id is None and prod_error is None:
                extra.append(_build_session_cookie_header(generate_client_id(), state.settings))
            return _json_response(200, state.settings.public_config(), extra_headers=extra)

        job_match = JOB_ROUTE_RE.match(path)
        if job_match:
            if prod_error is not None:
                return _json_response(503, {"error": prod_error})
            if client_id is None and not job_token:
                return _json_response(
                    401, {"error": "Session cookie or X-ARA-Job-Token header required."}
                )
            job = state.job_manager.get_job(job_match.group(1), client_id, job_token=job_token)
            if job is None:
                return _json_response(404, {"error": "Research session not found."})
            return _json_response(200, {"job": job})

        if path.startswith("/api/"):
            return _json_response(404, {"error": "API endpoint not found."})

        extra_static: list[tuple[str, str]] = []
        if client_id is None and prod_error is None and path in {"/", "/index.html"}:
            extra_static.append(_build_session_cookie_header(generate_client_id(), state.settings))
        return _static_response(
            path,
            if_none_match=hdrs.get("if-none-match", ""),
            extra_headers=extra_static,
        )

    if upper_method == "POST":
        if not is_same_origin(
            hdrs.get("origin", ""),
            hdrs.get("host", ""),
            hdrs.get("x-forwarded-host", ""),
            trust_forwarded_host=state.settings.trust_proxy_headers,
            referer_header=hdrs.get("referer", ""),
            sec_fetch_site=hdrs.get("sec-fetch-site", ""),
        ):
            return _json_response(403, {"error": "Cross-origin POST requests are not allowed."})

        if prod_error is not None and path.startswith("/api/research/"):
            return _json_response(503, {"error": prod_error})

        content_type = hdrs.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type and content_type != "application/json":
            return _json_response(
                415, {"error": "Unsupported Content-Type; application/json is required."}
            )

        cancel_match = JOB_CANCEL_RE.match(path)
        if cancel_match:
            allowed, retry_after = _check_post_rate_limit(
                state, client_id=client_id, client_ip=resolved_ip, path="/api/research/cancel"
            )
            if not allowed:
                return _json_response(
                    429,
                    {"error": "Rate limit exceeded. Please wait briefly before retrying."},
                    extra_headers=[("Retry-After", str(retry_after))],
                )
            if client_id is None and not job_token:
                return _json_response(
                    401, {"error": "Session cookie or X-ARA-Job-Token header required."}
                )
            cancelled = state.job_manager.cancel_job(
                cancel_match.group(1), client_id, job_token=job_token
            )
            if cancelled is None:
                return _json_response(404, {"error": "Research session not found."})
            return _json_response(200, {"job": cancelled})

        if path not in {"/api/research/analyze", "/api/research/start"}:
            return _json_response(404, {"error": "API endpoint not found."})

        cost = 2 if path == "/api/research/start" else 1
        allowed, retry_after = _check_post_rate_limit(
            state, client_id=client_id, client_ip=resolved_ip, path=path, cost=cost
        )
        if not allowed:
            return _json_response(
                429,
                {"error": "Rate limit exceeded. Please wait briefly before starting more requests."},
                extra_headers=[("Retry-After", str(retry_after))],
            )

        try:
            body = _parse_json_bytes(body_bytes)
            objective = validate_research_objective(body.get("objective", ""))

            if path == "/api/research/analyze":
                gemini = state.gemini_factory(state.settings)
                result = analyze_objective_clarity(objective, gemini)
                return _json_response(200, result)

            clarifications = validate_clarifications(body.get("clarifications"))
            gemini = state.gemini_factory(state.settings)
            if not gemini.configured:
                raise GeminiError(
                    "GEMINI_API_KEY is not configured. Add it to server environment variables.",
                    status_code=503,
                )

            extra_headers: list[tuple[str, str]] = []
            owner_id = client_id
            if owner_id is None:
                owner_id = generate_client_id()
                extra_headers.append(_build_session_cookie_header(owner_id, state.settings))

            new_job_token = generate_job_token()
            run_async = not serverless and os.getenv("VERCEL") != "1"
            job = state.job_manager.create_job(
                user_id=owner_id,
                objective=objective,
                clarifications=clarifications,
                gemini_client=gemini,
                token_hash=hash_job_token(new_job_token),
                background=run_async,
            )
            status = 202 if run_async else 200
            return _json_response(
                status,
                {"jobId": job["jobId"], "jobToken": new_job_token, "job": job},
                extra_headers=extra_headers,
            )
        except SecurityValidationError as exc:
            return _json_response(400, {"error": sanitize_error_message(str(exc))})
        except JobCapacityError as exc:
            return _json_response(
                429,
                {"error": sanitize_error_message(str(exc))},
                extra_headers=[("Retry-After", "5")],
            )
        except GeminiError as exc:
            return _json_response(exc.status_code, {"error": sanitize_error_message(str(exc))})

    return _json_response(405, {"error": "Method not allowed."})


def make_handler(state: AppState) -> type[BaseHTTPRequestHandler]:
    """Bind AppState onto a request handler class."""

    class ARARequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            print(f"[ARA] {self.address_string()} - {format % args}")

        def _headers_dict(self) -> dict[str, str]:
            return {k.lower(): v for k, v in self.headers.items()}

        def _write_response(
            self, status_code: int, headers: list[tuple[str, str]], body: bytes
        ) -> None:
            self.send_response(status_code)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(
            self,
            status_code: int,
            payload: dict[str, Any],
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            status, headers, body = _json_response(status_code, payload, extra_headers=extra_headers)
            self._write_response(status, headers, body)

        def _stream_job_events(self, job_id: str) -> None:
            prod_error = _production_config_error(state.settings)
            if prod_error is not None:
                self._send_json(503, {"error": prod_error})
                return

            hdrs = self._headers_dict()
            client_id = verify_signed_client_cookie(
                hdrs.get("cookie", ""), state.settings.session_secret
            )
            job_token = hdrs.get("x-ara-job-token", "").strip()
            if client_id is None and not job_token:
                self._send_json(401, {"error": "Session cookie or X-ARA-Job-Token header required."})
                return

            resolved_ip = extract_client_ip(
                self.client_address[0],
                hdrs.get("x-forwarded-for", ""),
                trust_proxy_headers=state.settings.trust_proxy_headers,
            )
            allowed, retry_after = state.ip_rate_limiter.allow(f"sse:{client_id or resolved_ip}")
            if not allowed:
                self._send_json(
                    429,
                    {"error": "Too many live stream requests."},
                    extra_headers=[("Retry-After", str(retry_after))],
                )
                return

            try:
                q = state.job_manager.subscribe(job_id, client_id, job_token=job_token)
            except StreamCapacityError as exc:
                self._send_json(
                    429,
                    {"error": sanitize_error_message(str(exc))},
                    extra_headers=[("Retry-After", "5")],
                )
                return

            if q is None:
                self._send_json(404, {"error": "Research session not found."})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.close_connection = True
            for name, value in _security_headers():
                self.send_header(name, value)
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
            path = urlparse(self.path).path
            stream_match = JOB_STREAM_RE.match(path)
            if stream_match:
                self._stream_job_events(stream_match.group(1))
                return

            status, headers, body = dispatch_request(
                state,
                method="GET",
                raw_path=self.path,
                headers_map=self._headers_dict(),
                client_ip=self.client_address[0],
                serverless=False,
            )
            self._write_response(status, headers, body)

        def do_POST(self) -> None:  # noqa: N802
            body_bytes = b""
            path = urlparse(self.path).path
            is_cancel = bool(JOB_CANCEL_RE.match(path))

            try:
                length_hdr = self.headers.get("Content-Length")
                if length_hdr:
                    content_length = int(length_hdr)
                    if content_length < 0 or content_length > MAX_BODY_BYTES:
                        raise SecurityValidationError("Request body size out of allowed bounds.")
                    if content_length > 0:
                        body_bytes = self.rfile.read(content_length)
                elif not is_cancel:
                    raise SecurityValidationError("Request body is required.")
            except (ValueError, SecurityValidationError) as exc:
                self._send_json(400, {"error": sanitize_error_message(str(exc))})
                return

            status, headers, body = dispatch_request(
                state,
                method="POST",
                raw_path=self.path,
                headers_map=self._headers_dict(),
                client_ip=self.client_address[0],
                body_bytes=body_bytes,
                serverless=False,
            )
            self._write_response(status, headers, body)

    return ARARequestHandler


def create_wsgi_app(state: AppState | None = None) -> Callable[..., Iterable[bytes]]:
    """Create a PEP 3333 WSGI callable for Vercel and WSGI servers."""
    app_state = state or create_app_state()

    def wsgi_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        method = environ.get("REQUEST_METHOD", "GET")
        raw_path = environ.get("PATH_INFO", "/")
        query = environ.get("QUERY_STRING", "")
        if query:
            raw_path = f"{raw_path}?{query}"

        headers_map: dict[str, str] = {}
        for key, value in environ.items():
            if key.startswith("HTTP_") and isinstance(value, str):
                hdr_name = key[5:].replace("_", "-").lower()
                headers_map[hdr_name] = value

        body_bytes = b""
        if method.upper() == "POST":
            try:
                content_length = int(environ.get("CONTENT_LENGTH") or 0)
            except ValueError:
                content_length = 0
            wsgi_input = environ.get("wsgi.input")
            if wsgi_input and content_length > 0:
                body_bytes = wsgi_input.read(min(content_length, MAX_BODY_BYTES + 1))

        status_code, headers, body = dispatch_request(
            app_state,
            method=method,
            raw_path=raw_path,
            headers_map=headers_map,
            client_ip=str(environ.get("REMOTE_ADDR", "vercel")),
            body_bytes=body_bytes,
            serverless=True,
        )
        reason = HTTPStatus(status_code).phrase
        start_response(f"{status_code} {reason}", headers)
        return [body]

    return wsgi_app


# Top-level WSGI entrypoint required by Vercel Python runtime.
app = create_wsgi_app()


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
    prod_error = _production_config_error(app_state.settings)
    if prod_error is not None:
        print(f"Configuration error: {prod_error}", file=sys.stderr)
        return 1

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
    print(f"Config status -> Gemini: {app_state.settings.gemini_configured}")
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
