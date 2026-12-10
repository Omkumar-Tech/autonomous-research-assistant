"""Integration tests for agent concurrency, cancellation, ownership isolation, HTTP/SSE, and WSGI."""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import threading
import time
import unittest
from typing import Any

from app.agent import ResearchJobManager
from app.config import Settings
from app.http_utils import http_request
from app.security import SlidingWindowRateLimiter
from server import (
    PID_FILE,
    app as vercel_wsgi_app,
    create_app_state,
    create_server,
    create_wsgi_app,
)


def _test_settings(port: int = 0) -> Settings:
    return Settings(
        port=port,
        host="127.0.0.1",
        app_env="test",
        gemini_api_key="test-gemini-key",
        gemini_model="gemini-3.5-flash-lite",
        google_search_api_key="",
        google_search_engine_id="",
        session_secret="integration-test-secret",
        rate_limit_per_minute=30,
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


class AgentAndApiTests(unittest.TestCase):
    def test_agent_executes_concurrently_and_adapts_on_source_failure(self) -> None:
        settings = _test_settings()
        # A 2-party barrier proves web_search and fetch_webpage tasks execute concurrently.
        concurrency_barrier = threading.Barrier(2, timeout=2.0)

        def fake_web_search(query: str, max_results: int = 5) -> dict[str, Any]:
            concurrency_barrier.wait()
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
                concurrency_barrier.wait()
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
            user_id="usr_1",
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
        # Raw excerpt is trimmed from finished job memory snapshot
        self.assertTrue(all("excerpt" not in s for s in job["sources"]))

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
            user_id="usr_1",
            objective="Research renewable energy developments in India",
            gemini_client=gemini,  # type: ignore[arg-type]
            background=False,
        )
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["report"]["sources"], [])
        self.assertEqual(job["report"]["keyFindings"], [])

    def test_job_manager_prunes_old_jobs_and_supports_cancellation(self) -> None:
        settings = _test_settings()
        slow_gate = threading.Event()

        def slow_search(query: str, max_results: int = 5) -> dict[str, Any]:
            slow_gate.wait(timeout=2.0)
            return {"ok": True, "results": []}

        manager = ResearchJobManager(
            settings,
            tool_overrides={"web_search": slow_search, "fetch_webpage": lambda **_: {"ok": False}},
            max_jobs=5,
        )
        gemini = FakeGeminiClient(settings, trigger_adaptation=False)
        job = manager.create_job(
            user_id="usr_cancel",
            objective="Research renewable energy developments in India",
            gemini_client=gemini,  # type: ignore[arg-type]
            background=True,
        )
        time.sleep(0.1)
        cancelled = manager.cancel_job(job["jobId"], "usr_cancel")
        slow_gate.set()
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled["status"], "cancelled")

        # Verify bounded eviction at max_jobs=5
        fast_mgr = ResearchJobManager(
            settings,
            tool_overrides={
                "web_search": lambda **_: {"ok": True, "results": [{"title": "T", "url": "https://example.org/a", "snippet": "S"}]},
                "fetch_webpage": lambda **_: {"ok": True, "url": "https://example.org/a", "title": "T", "excerpt": "Long enough excerpt text for testing eviction cleanly."},
            },
            max_jobs=5,
        )
        created_ids = []
        for idx in range(7):
            j = fast_mgr.create_job(
                user_id="usr_prune",
                objective=f"Research renewable energy {idx}",
                gemini_client=FakeGeminiClient(settings),  # type: ignore[arg-type]
                background=False,
            )
            created_ids.append(j["jobId"])
        self.assertIsNone(fast_mgr.get_job(created_ids[0], "usr_prune"))
        self.assertIsNotNone(fast_mgr.get_job(created_ids[-1], "usr_prune"))

    def test_http_server_ownership_isolation_rate_limit_and_sse(self) -> None:
        settings = _test_settings()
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
            gemini_factory=lambda s: FakeGeminiClient(s, trigger_adaptation=False),  # type: ignore[return-value]
            tool_overrides=tool_overrides,
            rate_limiter=SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0),
        )
        server = create_server(state)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        try:
            health = http_request("GET", f"{base}/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertIn("content-security-policy", health.headers)

            pub = http_request("GET", f"{base}/api/public-config")
            self.assertEqual(pub.status_code, 200)
            self.assertNotIn("test-gemini-key", pub.text())
            self.assertIn("ara_sid=", pub.headers.get("set-cookie", ""))

            # Blocked paths and empty/bad requests
            self.assertEqual(http_request("GET", f"{base}/server.py").status_code, 404)
            self.assertEqual(http_request("GET", f"{base}/.env.example").status_code, 404)
            self.assertEqual(http_request("GET", f"{base}/index.html").status_code, 200)
            self.assertEqual(
                http_request("POST", f"{base}/api/research/start", json_body={"objective": ""}).status_code,
                400,
            )
            self.assertEqual(
                http_request(
                    "POST",
                    f"{base}/api/research/start",
                    headers={"Origin": "https://evil.example"},
                    json_body={"objective": "Research solar energy in India"},
                ).status_code,
                403,
            )

            analyze = http_request(
                "POST",
                f"{base}/api/research/analyze",
                json_body={"objective": "Research renewable energy developments in India"},
            )
            self.assertEqual(analyze.status_code, 200)
            self.assertFalse(analyze.json()["needsClarification"])

            # User A starts a job -> receives HttpOnly ara_sid cookie AND jobToken
            started = http_request(
                "POST",
                f"{base}/api/research/start",
                json_body={"objective": "Research renewable energy developments in India"},
            )
            self.assertEqual(started.status_code, 202)
            job_id = started.json()["jobId"]
            job_token = started.json()["jobToken"]
            cookie_hdr = started.headers.get("set-cookie", "").split(";", 1)[0]

            # Unauthenticated request (no cookie, no job token) -> 401
            self.assertEqual(http_request("GET", f"{base}/api/research/{job_id}").status_code, 401)
            self.assertEqual(http_request("GET", f"{base}/api/research/{job_id}/stream").status_code, 401)

            # Different user / wrong token -> 404 (isolation)
            self.assertEqual(
                http_request(
                    "GET",
                    f"{base}/api/research/{job_id}",
                    headers={"X-ARA-Job-Token": "wrong-token"},
                ).status_code,
                404,
            )
            self.assertEqual(
                http_request(
                    "POST",
                    f"{base}/api/research/{job_id}/cancel",
                    headers={"X-ARA-Job-Token": "wrong-token"},
                ).status_code,
                404,
            )

            # Owner via cookie polls until complete
            final_job: dict[str, Any] = {}
            for _ in range(30):
                res = http_request(
                    "GET",
                    f"{base}/api/research/{job_id}",
                    headers={"Cookie": cookie_hdr},
                )
                self.assertEqual(res.status_code, 200)
                final_job = res.json()["job"]
                if final_job["status"] in {"completed", "completed_with_limitations", "failed"}:
                    break
                time.sleep(0.05)

            self.assertEqual(final_job["status"], "completed")
            self.assertIsNotNone(final_job["report"])

            # Owner via X-ARA-Job-Token accesses SSE stream
            sse = http_request(
                "GET",
                f"{base}/api/research/{job_id}/stream",
                headers={"X-ARA-Job-Token": job_token},
            )
            self.assertEqual(sse.status_code, 200)
            self.assertIn("text/event-stream", sse.headers.get("content-type", ""))
            self.assertIn("event: end", sse.text())

            # Rate limiter kicks in with 429
            got_429 = False
            for _ in range(6):
                r = http_request(
                    "POST",
                    f"{base}/api/research/analyze",
                    headers={"Cookie": cookie_hdr},
                    json_body={"objective": "Research solar energy in India"},
                )
                if r.status_code == 429:
                    got_429 = True
                    break
            self.assertTrue(got_429)
        finally:
            server.shutdown()
            server.server_close()

    def test_server_prevents_duplicate_launch_and_supports_clean_restart(self) -> None:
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

        server2 = create_server(create_app_state(settings=_test_settings(port=port)))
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
        self.assertTrue(callable(vercel_wsgi_app))

        settings = _test_settings()
        state = create_app_state(
            settings=settings,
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

        body_chunks = list(
            wsgi_app({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/health", "QUERY_STRING": ""}, start_response)
        )
        self.assertTrue(captured["status"].startswith("200"))
        self.assertEqual(json.loads(b"".join(body_chunks))["status"], "ok")

        payload = json.dumps({"objective": "Research renewable energy developments in India"}).encode("utf-8")
        res_chunks = list(
            wsgi_app(
                {
                    "REQUEST_METHOD": "POST",
                    "PATH_INFO": "/api/research/start",
                    "QUERY_STRING": "",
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
        self.assertIn("jobToken", data)


if __name__ == "__main__":
    unittest.main()
