"""Integration tests for autonomous agent adaptation, failure handling, and HTTP/SSE API."""

from __future__ import annotations

import json
import threading
import time
import unittest
from typing import Any

from app.agent import ResearchJobManager
from app.config import Settings
from app.http_utils import http_request
from app.security import AuthError, AuthenticatedUser
from server import app as vercel_wsgi_app, create_app_state, create_server, create_wsgi_app


def _test_settings() -> Settings:
    return Settings(
        port=0,
        host="127.0.0.1",
        app_env="test",
        gemini_api_key="test-gemini-key",
        gemini_model="gemini-2.5-flash",
        google_search_api_key="",
        google_search_engine_id="",
        firebase_web_api_key="test-fb-key",
        firebase_auth_domain="test.firebaseapp.com",
        firebase_project_id="test-proj",
        firebase_storage_bucket="test-proj.appspot.com",
        firebase_messaging_sender_id="123",
        firebase_app_id="1:123:web:xyz",
        firebase_enable_google_signin=False,
    )


class FakeGeminiClient:
    """Deterministic Gemini double that simulates planning, gap analysis, and adaptation."""

    def __init__(self, settings: Settings, *, trigger_adaptation: bool = False) -> None:
        self.settings = settings
        self.configured = True
        self.trigger_adaptation = trigger_adaptation
        self.analysis_calls = 0

    def generate_json(self, *, prompt: str, system_instruction: str, temperature: float = 0.2) -> dict[str, Any]:
        if "needsClarification" in prompt:
            if len(prompt) < 100 and "AI" in prompt:
                return {
                    "needsClarification": True,
                    "reason": "Too broad.",
                    "questions": [{"id": "q1", "question": "Which industry?", "placeholder": "Healthcare"}],
                    "interpretedQuestion": "AI applications",
                }
            return {
                "needsClarification": False,
                "reason": "Clear objective.",
                "questions": [],
                "interpretedQuestion": "Renewable energy developments in India",
            }

        if '"mainQuestion"' in prompt:
            return {
                "mainQuestion": "What are recent renewable energy developments in India?",
                "subQuestions": ["Installed solar/wind capacity", "Policy targets"],
                "requiredInformation": ["Capacity statistics", "Government initiatives"],
                "scopeSummary": "India renewable energy progress",
            }

        if '"tasks"' in prompt:
            tasks = [
                {
                    "title": "Search India renewable capacity",
                    "tool": "web_search",
                    "queryOrUrl": "India renewable energy capacity 2025",
                    "rationale": "Find current generation stats.",
                },
                {
                    "title": "Fetch overview page",
                    "tool": "fetch_webpage",
                    "queryOrUrl": "https://example.org/broken-source"
                    if self.trigger_adaptation
                    else "https://example.org/india-energy",
                    "rationale": "Read detailed source.",
                },
            ]
            return {"tasks": tasks}

        if '"sufficient"' in prompt:
            self.analysis_calls += 1
            if self.trigger_adaptation and self.analysis_calls == 1:
                return {
                    "sufficient": False,
                    "keyObservations": ["Initial web results found, primary page failed."],
                    "gaps": ["Missing detailed solar capacity breakdown."],
                }
            return {
                "sufficient": True,
                "keyObservations": ["Solar and wind capacity expanded significantly."],
                "gaps": [],
            }

        if '"followUpTasks"' in prompt:
            return {
                "decision": "adapt_and_search",
                "reasoning": "Primary URL returned 403; switching to Wikipedia background lookup.",
                "followUpTasks": [
                    {
                        "title": "Fallback Wikipedia lookup",
                        "tool": "search_wikipedia",
                        "queryOrUrl": "Renewable energy in India",
                        "rationale": "Recover missing overview data.",
                    }
                ],
            }

        if '"detailedReport"' in prompt:
            return {
                "summary": "India has expanded renewable energy capacity across solar and wind.",
                "keyFindings": ["Solar capacity leads renewable additions in India."],
                "detailedReport": "## Overview\nVerified sources confirm sustained solar growth.",
                "limitations": ["One requested webpage returned HTTP 403."]
                if self.trigger_adaptation
                else [],
            }

        raise AssertionError(f"Unexpected prompt in FakeGeminiClient: {prompt[:120]}")


def _mock_tools_success(**kwargs: Any) -> dict[str, Any]:
    return {}


class AgentAndApiTests(unittest.TestCase):
    def test_agent_executes_and_adapts_on_source_failure(self) -> None:
        settings = _test_settings()

        def fake_web_search(query: str, max_results: int = 5) -> dict[str, Any]:
            return {
                "ok": True,
                "tool": "web_search",
                "results": [
                    {
                        "title": "India Energy Report",
                        "url": "https://example.org/india-energy",
                        "snippet": "Solar capacity reached new highs.",
                    }
                ],
            }

        def fake_fetch(url: str) -> dict[str, Any]:
            if "broken-source" in url:
                return {"ok": False, "tool": "fetch_webpage", "url": url, "statusCode": 403, "error": "Source unavailable (HTTP 403)."}
            return {
                "ok": True,
                "tool": "fetch_webpage",
                "url": url,
                "title": "India Energy Report",
                "excerpt": "India renewable energy capacity continues to grow across solar and wind sectors.",
            }

        def fake_wiki(query: str, limit: int = 4) -> dict[str, Any]:
            return {
                "ok": True,
                "tool": "search_wikipedia",
                "results": [
                    {
                        "title": "Renewable energy in India",
                        "url": "https://en.wikipedia.org/wiki/Renewable_energy_in_India",
                        "snippet": "India is a major producer of renewable energy.",
                    }
                ],
            }

        manager = ResearchJobManager(
            settings,
            tool_overrides={
                "web_search": fake_web_search,
                "fetch_webpage": fake_fetch,
                "search_wikipedia": fake_wiki,
            },
        )
        gemini = FakeGeminiClient(settings, trigger_adaptation=True)
        job = manager.create_job(
            user_id="user_1",
            objective="Research renewable energy developments in India",
            gemini_client=gemini,  # type: ignore[arg-type]
            background=False,
        )

        self.assertEqual(job["status"], "completed_with_limitations")
        self.assertEqual(len(job["adaptations"]), 1)
        self.assertEqual(job["adaptations"][0]["decision"], "adapt_and_search")
        self.assertTrue(any(t["adapted"] for t in job["plan"]))
        self.assertTrue(any(t["status"] == "failed" for t in job["plan"]))
        self.assertTrue(
            any("https://en.wikipedia.org/wiki/Renewable_energy_in_India" == s["url"] for s in job["report"]["sources"])
        )

    def test_agent_fails_honestly_when_all_sources_fail(self) -> None:
        settings = _test_settings()
        manager = ResearchJobManager(
            settings,
            tool_overrides={
                "web_search": lambda **_: {"ok": False, "error": "Search offline", "results": []},
                "fetch_webpage": lambda **_: {"ok": False, "error": "HTTP 503"},
                "search_wikipedia": lambda **_: {"ok": False, "error": "Wiki offline", "results": []},
            },
        )
        gemini = FakeGeminiClient(settings, trigger_adaptation=True)
        job = manager.create_job(
            user_id="user_1",
            objective="Research renewable energy developments in India",
            gemini_client=gemini,  # type: ignore[arg-type]
            background=False,
        )
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["report"]["sources"], [])
        self.assertEqual(job["report"]["keyFindings"], [])

    def test_http_server_auth_isolation_and_sse_stream(self) -> None:
        settings = _test_settings()

        def fake_verifier(token: str, _: Settings) -> AuthenticatedUser:
            if token == "token-user-a":
                return AuthenticatedUser(uid="user-a", email="a@example.com", email_verified=True)
            if token == "token-user-b":
                return AuthenticatedUser(uid="user-b", email="b@example.com", email_verified=True)
            raise AuthError("Invalid token", status_code=401)

        tool_overrides = {
            "web_search": lambda **_: {
                "ok": True,
                "results": [{"title": "Clean Energy", "url": "https://example.org/india-energy", "snippet": "Growth data."}],
            },
            "fetch_webpage": lambda url: {
                "ok": True,
                "url": url,
                "title": "Clean Energy",
                "excerpt": "Detailed solar growth data across Indian states.",
            },
            "search_wikipedia": lambda **_: {"ok": True, "results": []},
        }

        state = create_app_state(
            settings=settings,
            token_verifier=fake_verifier,
            gemini_factory=lambda s: FakeGeminiClient(s, trigger_adaptation=False),  # type: ignore[return-value]
            tool_overrides=tool_overrides,
        )
        server = create_server(state)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        try:
            # Public health & config
            health = http_request("GET", f"{base}/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["geminiConfigured"])

            pub = http_request("GET", f"{base}/api/public-config")
            self.assertEqual(pub.status_code, 200)
            self.assertNotIn("test-gemini-key", pub.text())

            # Sensitive files must NOT be served statically
            self.assertEqual(http_request("GET", f"{base}/server.py").status_code, 404)
            self.assertEqual(http_request("GET", f"{base}/.env.example").status_code, 404)
            self.assertEqual(http_request("GET", f"{base}/index.html").status_code, 200)

            # Unauthenticated request rejected
            unauth = http_request(
                "POST",
                f"{base}/api/research/start",
                json_body={"objective": "Research solar energy in India"},
            )
            self.assertEqual(unauth.status_code, 401)

            # Authenticated analyze
            analyze = http_request(
                "POST",
                f"{base}/api/research/analyze",
                headers={"Authorization": "Bearer token-user-a"},
                json_body={"objective": "Research renewable energy developments in India"},
            )
            self.assertEqual(analyze.status_code, 200)
            self.assertFalse(analyze.json()["needsClarification"])

            # Start research as User A
            started = http_request(
                "POST",
                f"{base}/api/research/start",
                headers={"Authorization": "Bearer token-user-a"},
                json_body={"objective": "Research renewable energy developments in India"},
            )
            self.assertEqual(started.status_code, 202)
            job_id = started.json()["jobId"]

            # User B cannot access User A's job
            forbidden = http_request(
                "GET",
                f"{base}/api/research/{job_id}",
                headers={"Authorization": "Bearer token-user-b"},
            )
            self.assertEqual(forbidden.status_code, 404)

            # Wait briefly for background job completion and verify User A gets full report
            final_job: dict[str, Any] = {}
            for _ in range(30):
                res = http_request(
                    "GET",
                    f"{base}/api/research/{job_id}",
                    headers={"Authorization": "Bearer token-user-a"},
                )
                final_job = res.json()["job"]
                if final_job["status"] in {"completed", "completed_with_limitations", "failed"}:
                    break
                time.sleep(0.05)

            self.assertEqual(final_job["status"], "completed")
            self.assertIsNotNone(final_job["report"])

            # SSE stream returns snapshot + end cleanly
            sse = http_request(
                "GET",
                f"{base}/api/research/{job_id}/stream",
                headers={"Authorization": "Bearer token-user-a"},
            )
            self.assertEqual(sse.status_code, 200)
            self.assertIn("text/event-stream", sse.headers.get("content-type", ""))
            self.assertIn("event: end", sse.text())
        finally:
            server.shutdown()
            server.server_close()

    def test_server_prevents_duplicate_launch_and_supports_clean_restart(self) -> None:
        import os
        import subprocess

        settings = _test_settings()
        state = create_app_state(settings=settings)
        server1 = create_server(state)
        self.assertTrue(server1.daemon_threads)
        self.assertTrue(server1.allow_reuse_address)
        port = server1.server_address[1]
        thread = threading.Thread(target=server1.serve_forever, daemon=True)
        thread.start()

        try:
            env = os.environ.copy()
            env["HOST"] = "127.0.0.1"
            env["PORT"] = str(port)
            dup = subprocess.run(
                ["python", "server.py"],
                cwd=os.getcwd(),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(dup.returncode, 1)
            self.assertIn("already running", dup.stderr)
        finally:
            server1.shutdown_event.set()
            server1.shutdown()
            server1.server_close()

        # Verify restarting on the exact same port succeeds cleanly after shutdown
        restarted_settings = Settings(
            port=port,
            host="127.0.0.1",
            app_env="test",
            gemini_api_key="",
            gemini_model="gemini-2.5-flash",
            google_search_api_key="",
            google_search_engine_id="",
            firebase_web_api_key="",
            firebase_auth_domain="",
            firebase_project_id="",
            firebase_storage_bucket="",
            firebase_messaging_sender_id="",
            firebase_app_id="",
            firebase_enable_google_signin=False,
        )
        server2 = create_server(create_app_state(settings=restarted_settings))
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        try:
            health = http_request("GET", f"http://127.0.0.1:{port}/api/health")
            self.assertEqual(health.status_code, 200)
        finally:
            server2.shutdown_event.set()
            server2.shutdown()
            server2.server_close()

    def test_stop_flag_stops_running_subprocess_and_cleans_pid_file(self) -> None:
        import os
        import socket
        import subprocess
        from server import PID_FILE

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]

        env = os.environ.copy()
        env["HOST"] = "127.0.0.1"
        env["PORT"] = str(free_port)

        proc = subprocess.Popen(
            ["python", "-u", "server.py"],
            cwd=os.getcwd(),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(40):
                if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(proc.pid):
                    break
                time.sleep(0.05)
            self.assertEqual(PID_FILE.read_text(encoding="utf-8").strip(), str(proc.pid))

            stop_res = subprocess.run(
                ["python", "server.py", "--stop"],
                cwd=os.getcwd(),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(stop_res.returncode, 0)
            proc.wait(timeout=5)
            self.assertFalse(PID_FILE.exists())
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_wsgi_app_entrypoint_handles_serverless_research(self) -> None:
        import io

        self.assertTrue(callable(vercel_wsgi_app))

        settings = _test_settings()
        state = create_app_state(
            settings=settings,
            token_verifier=lambda tok, _: AuthenticatedUser(uid="wsgi-user", email="u@example.com"),
            gemini_factory=lambda s: FakeGeminiClient(s, trigger_adaptation=False),  # type: ignore[return-value]
            tool_overrides={
                "web_search": lambda **_: {
                    "ok": True,
                    "results": [{"title": "Solar India", "url": "https://example.org/india-energy", "snippet": "Growth."}],
                },
                "fetch_webpage": lambda url: {
                    "ok": True,
                    "url": url,
                    "title": "Solar India",
                    "excerpt": "India solar capacity growth report.",
                },
                "search_wikipedia": lambda **_: {"ok": True, "results": []},
            },
        )
        wsgi_app = create_wsgi_app(state)

        captured: dict[str, Any] = {}

        def start_response(status: str, headers: list[tuple[str, str]]) -> None:
            captured["status"] = status
            captured["headers"] = dict(headers)

        # GET /api/health
        body_chunks = list(
            wsgi_app({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/health", "QUERY_STRING": ""}, start_response)
        )
        self.assertTrue(captured["status"].startswith("200"))
        self.assertEqual(json.loads(b"".join(body_chunks))["status"], "ok")

        # POST /api/research/start runs synchronously in serverless WSGI mode
        payload = json.dumps({"objective": "Research renewable energy developments in India"}).encode("utf-8")
        res_chunks = list(
            wsgi_app(
                {
                    "REQUEST_METHOD": "POST",
                    "PATH_INFO": "/api/research/start",
                    "QUERY_STRING": "",
                    "HTTP_AUTHORIZATION": "Bearer valid-token",
                    "CONTENT_LENGTH": str(len(payload)),
                    "wsgi.input": io.BytesIO(payload),
                },
                start_response,
            )
        )
        self.assertTrue(captured["status"].startswith("200"))
        data = json.loads(b"".join(res_chunks))
        self.assertEqual(data["job"]["status"], "completed")
        self.assertIsNotNone(data["job"]["report"])


if __name__ == "__main__":
    unittest.main()
