"""Tests for security validation, SSRF, rate limiting, Gemini retries, caching, and config privacy."""

from __future__ import annotations

import io
import os
import socket
import time
import urllib.error
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from app.config import ROOT_DIR, Settings, load_settings
from app.gemini_client import GeminiClient, GeminiError
from app.http_utils import HttpResponse
from app.security import (
    SecurityValidationError,
    SlidingWindowRateLimiter,
    extract_client_ip,
    generate_job_token,
    hash_job_token,
    is_same_origin,
    sanitize_error_message,
    sign_client_id,
    validate_clarifications,
    validate_external_url,
    validate_research_objective,
    verify_job_token,
    verify_signed_client_cookie,
)
from app.tools import (
    _parse_bing_news_rss,
    _parse_ddg_results,
    _reconstruct_openalex_abstract,
    clear_tool_cache,
    extract_html_text,
    fetch_webpage,
    search_web,
    search_wikipedia,
)


def _sample_settings(gemini_key: str = "secret-gemini-123", search_key: str = "secret-search-456") -> Settings:
    return Settings(
        port=8080,
        host="127.0.0.1",
        app_env="test",
        gemini_api_key=gemini_key,
        gemini_model="gemini-3.5-flash-lite",
        google_search_api_key=search_key,
        google_search_engine_id="engine-123",
        session_secret="unit-test-session-secret",
        rate_limit_per_minute=20,
    )


class SecurityAndConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_tool_cache()

    def test_public_config_never_exposes_server_secrets(self) -> None:
        settings = _sample_settings()
        public = settings.public_config()
        serialized = str(public)
        self.assertNotIn("secret-gemini-123", serialized)
        self.assertNotIn("secret-search-456", serialized)
        self.assertNotIn("unit-test-session-secret", serialized)
        self.assertTrue(public["geminiConfigured"])

    def test_placeholder_keys_treated_as_unconfigured(self) -> None:
        settings = _sample_settings(gemini_key="your_google_gemini_api_key_here")
        self.assertFalse(settings.gemini_configured)
        public = settings.public_config()
        self.assertIn("GEMINI_API_KEY", public["missingEnvVars"])

    def test_frontend_has_no_firebase_or_api_secrets_and_valid_dom_ids(self) -> None:
        import re

        html_text = Path(ROOT_DIR / "index.html").read_text(encoding="utf-8")
        app_js = Path(ROOT_DIR / "js" / "app.js").read_text(encoding="utf-8")
        html_ids = set(re.findall(r'id="([^"]+)"', html_text))
        js_ids = set(re.findall(r'\bel\("([^"]+)"\)', app_js))
        # Dynamic clarification inputs are created as id="clarify-${i}" before el("clarify-0")?.focus()
        self.assertIn('id="clarify-${i}"', app_js)
        self.assertEqual(sorted(js_ids - html_ids - {"clarify-0"}), [])

        for frontend_file in (
            Path(ROOT_DIR / "index.html"),
            Path(ROOT_DIR / "js" / "app.js"),
            Path(ROOT_DIR / "js" / "api.js"),
            Path(ROOT_DIR / "js" / "markdown.js"),
        ):
            content = frontend_file.read_text(encoding="utf-8")
            self.assertNotIn("AIza", content)
            self.assertNotIn("firebase", content.lower())
            self.assertNotIn("generativelanguage.googleapis.com", content)

    def test_markdown_xss_prevention_contract(self) -> None:
        md_js = Path(ROOT_DIR / "js" / "markdown.js").read_text(encoding="utf-8")
        app_js = Path(ROOT_DIR / "js" / "app.js").read_text(encoding="utf-8")
        api_js = Path(ROOT_DIR / "js" / "api.js").read_text(encoding="utf-8")
        html_text = Path(ROOT_DIR / "index.html").read_text(encoding="utf-8")

        self.assertIn("escapeHtml", md_js)
        self.assertIn("sanitizeExternalUrl", md_js)
        self.assertIn("() => `<a href=", md_js)
        self.assertIn('rel="noopener noreferrer"', md_js)
        self.assertIn("sanitizeExternalUrl", app_js)
        self.assertIn('replaceAll("\\r\\n", "\\n")', api_js)
        self.assertIn('<option value="cancelled">', html_text)

    def test_objective_and_clarification_validation(self) -> None:
        cleaned = validate_research_objective("  Renewable   energy in India  ")
        self.assertEqual(cleaned, "Renewable energy in India")

        for bad in ("", "   ", "short", "x" * 2001):
            with self.assertRaises(SecurityValidationError):
                validate_research_objective(bad)

        with self.assertRaises(SecurityValidationError):
            validate_research_objective(123)  # type: ignore[arg-type]

        res = validate_clarifications({"Scope?": "  India 2024-2026  ", "": "ignored"})
        self.assertEqual(res, {"Scope?": "India 2024-2026"})

    def test_signed_cookie_job_token_origin_and_redaction(self) -> None:
        signed = sign_client_id("usr_abcdef123456", "my-secret")
        self.assertEqual(verify_signed_client_cookie(f"ara_sid={signed}", "my-secret"), "usr_abcdef123456")
        self.assertIsNone(verify_signed_client_cookie(f"ara_sid={signed}tamper", "my-secret"))
        self.assertIsNone(verify_signed_client_cookie("ara_sid=bad.sig", "my-secret"))

        tok = generate_job_token()
        digest = hash_job_token(tok)
        self.assertTrue(verify_job_token(tok, digest))
        self.assertFalse(verify_job_token("wrong-token", digest))

        self.assertTrue(is_same_origin("http://127.0.0.1:8080", "127.0.0.1:8080"))
        # Untrusted X-Forwarded-Host must NOT bypass origin validation by default
        self.assertFalse(
            is_same_origin(
                "https://evil.example",
                "127.0.0.1:8080",
                forwarded_host_header="evil.example",
            )
        )
        self.assertTrue(
            is_same_origin(
                "https://ara-app.vercel.app",
                "127.0.0.1:3000",
                forwarded_host_header="ara-app.vercel.app",
                trust_forwarded_host=True,
            )
        )
        self.assertFalse(is_same_origin("https://evil.example", "127.0.0.1:8080"))
        self.assertFalse(
            is_same_origin("", "127.0.0.1:8080", sec_fetch_site="cross-site")
        )
        self.assertFalse(
            is_same_origin("", "127.0.0.1:8080", referer_header="https://evil.example/csrf")
        )

        # Client IP extraction trusts X-Forwarded-For only when explicitly enabled
        self.assertEqual(
            extract_client_ip("10.0.0.1", "203.0.113.5, 10.0.0.1", trust_proxy_headers=False),
            "10.0.0.1",
        )
        self.assertEqual(
            extract_client_ip("10.0.0.1", "203.0.113.5, 10.0.0.1", trust_proxy_headers=True),
            "203.0.113.5",
        )
        # Empty secret must fail safely
        with self.assertRaises(ValueError):
            sign_client_id("usr_abcdef123456", "")
        self.assertIsNone(verify_signed_client_cookie(f"ara_sid={signed}", ""))

        redacted = sanitize_error_message("Failed with key AQ.Ab8RN6LIZqqA0tzFSfmPAVIc1lFx and AIzaSyC6a2hGcX0GM3knXcxFPn")
        self.assertNotIn("AQ.Ab8RN6", redacted)
        self.assertNotIn("AIzaSy", redacted)
        self.assertIn("[REDACTED_KEY]", redacted)

    def test_production_requires_stable_session_secret(self) -> None:
        env_missing = {
            "APP_ENV": "production",
            "GEMINI_API_KEY": "secret-gemini-123",
            "ARA_SESSION_SECRET": "",
        }
        with patch.dict(os.environ, env_missing, clear=False):
            with patch("app.config._load_dotenv_file"):
                cfg = load_settings()
        self.assertTrue(cfg.is_production)
        self.assertFalse(cfg.session_secret_configured)
        self.assertTrue(cfg.validate_production_config())
        self.assertIn("ARA_SESSION_SECRET", cfg.public_config()["missingEnvVars"])

        env_short = {**env_missing, "ARA_SESSION_SECRET": "too-short-secret"}
        with patch.dict(os.environ, env_short, clear=False):
            with patch("app.config._load_dotenv_file"):
                cfg_short = load_settings()
        self.assertFalse(cfg_short.session_secret_configured)

        env_valid = {
            **env_missing,
            "ARA_SESSION_SECRET": "a" * 40,
        }
        with patch.dict(os.environ, env_valid, clear=False):
            with patch("app.config._load_dotenv_file"):
                cfg_valid = load_settings()
        self.assertTrue(cfg_valid.session_secret_configured)
        self.assertEqual(cfg_valid.validate_production_config(), [])

    def test_rate_limiter_blocks_and_recovers(self) -> None:
        limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=1.0)
        self.assertEqual(limiter.allow("u1")[0], True)
        self.assertEqual(limiter.allow("u1")[0], True)
        allowed, retry_after = limiter.allow("u1")
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry_after, 1)
        self.assertTrue(limiter.allow("u2")[0])

    def test_ssrf_blocks_internal_targets_and_redirects(self) -> None:
        unsafe_urls = [
            "http://127.0.0.1:8080/admin",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "http://100.64.0.1/",
            "http://100.127.255.254/status",
            "http://192.0.2.1/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:100.64.0.1]/",
            "http://[fc00::1]/",
            "http://[fe80::1%25lo0]/",
            "https://user:pass@example.com/",
            "file:///etc/passwd",
            "http://service.internal/api",
        ]
        for url in unsafe_urls:
            with self.subTest(url=url):
                with self.assertRaises(SecurityValidationError):
                    validate_external_url(url, resolve_dns=False)

        safe = validate_external_url("https://en.wikipedia.org/wiki/Solar_power", resolve_dns=False)
        self.assertEqual(safe, "https://en.wikipedia.org/wiki/Solar_power")

        # Redirect to loopback must be blocked by fetch_webpage
        with patch("app.tools.validate_external_url", side_effect=["https://example.org/start", SecurityValidationError("Blocked non-public IP address: 127.0.0.1")]):
            with patch("app.tools.http_request", return_value=HttpResponse(302, {"location": "http://127.0.0.1/admin"}, b"", "https://example.org/start")):
                res = fetch_webpage("https://example.org/start")
        self.assertFalse(res["ok"])
        self.assertIn("Blocked", res["error"])

    def test_dns_rebinding_pinned_ip_prevents_second_dns_lookup(self) -> None:
        dns_calls: list[tuple[Any, ...]] = []
        connect_targets: list[tuple[str, int]] = []

        def fake_getaddrinfo(host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0):  # type: ignore[no-untyped-def]
            dns_calls.append((host, port, flags))
            if host == "rebind.example":
                # First DNS resolution returns public IP; a second lookup would be malicious rebinding!
                if len([c for c in dns_calls if c[0] == "rebind.example"]) == 1:
                    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 0))]
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 0))]
            if host == "93.184.216.34":
                self.assertTrue(flags & socket.AI_NUMERICHOST)
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", int(port or 80)))]
            raise AssertionError(f"Unexpected DNS lookup for {host!r}")

        body_bytes = b"<html><title>Pinned</title><body><p>" + b"Valid public research content. " * 4 + b"</p></body></html>"
        raw_http = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
            + str(len(body_bytes)).encode("ascii")
            + b"\r\n\r\n"
            + body_bytes
        )
        fake_sock = MagicMock()
        fake_sock.connect.side_effect = lambda addr: connect_targets.append(addr)
        fake_sock.makefile.return_value = io.BytesIO(raw_http)

        with patch("app.security.socket.getaddrinfo", side_effect=fake_getaddrinfo):
            with patch("app.http_utils.socket.getaddrinfo", side_effect=fake_getaddrinfo):
                with patch("app.http_utils.socket.socket", return_value=fake_sock):
                    res = fetch_webpage("http://rebind.example/report", use_cache=False)

        self.assertTrue(res["ok"])
        self.assertEqual(res["title"], "Pinned")
        self.assertEqual(connect_targets, [("93.184.216.34", 80)])
        self.assertEqual([c[0] for c in dns_calls], ["rebind.example", "93.184.216.34"])

    def test_html_extraction_strips_scripts(self) -> None:
        raw = (
            "<html><head><title>Solar Report</title><style>.a{color:red}</style></head>"
            "<body><script>alert(1)</script><h1>India Solar</h1>"
            "<p>Installed solar capacity grew rapidly.</p></body></html>"
        )
        title, body = extract_html_text(raw)
        self.assertEqual(title, "Solar Report")
        self.assertIn("Installed solar capacity grew rapidly.", body)
        self.assertNotIn("alert(1)", body)
        self.assertNotIn("color:red", body)

    def test_ddg_and_bing_parsers_and_openalex(self) -> None:
        sample_html = """
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fmnre.gov.in%2Fsolar">MNRE Solar</a>
        <div class="result__snippet">Official ministry data.</div>
        <a class="result__a" href="http://127.0.0.1/secret">Localhost Trap</a>
        <div class="result__snippet">Should be skipped.</div>
        """
        results = _parse_ddg_results(sample_html, limit=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://mnre.gov.in/solar")

        rss = """<?xml version="1.0" encoding="utf-8"?>
        <rss><channel>
          <item>
            <title>India Solar Surge</title>
            <link>http://www.bing.com/news/apiclick.aspx?url=https%3A%2F%2Fexample.org%2Findia-solar&amp;c=1</link>
            <description>Installed capacity crossed 100 GW.</description>
          </item>
          <item>
            <title>Localhost Trap</title>
            <link>http://www.bing.com/news/apiclick.aspx?url=http%3A%2F%2F127.0.0.1%2Fadmin&amp;c=2</link>
            <description>Unsafe target.</description>
          </item>
        </channel></rss>
        """
        rss_results = _parse_bing_news_rss(rss, limit=5)
        self.assertEqual(len(rss_results), 1)
        self.assertEqual(rss_results[0]["url"], "https://example.org/india-solar")

        inv = {"Solar": [0], "energy": [1], "grows": [2], "fast": [3]}
        self.assertEqual(_reconstruct_openalex_abstract(inv), "Solar energy grows fast")
        # Non-int / negative positions in malformed OpenAlex payload are ignored safely
        self.assertEqual(
            _reconstruct_openalex_abstract({"bad": ["x", -1], "good": [0]}),  # type: ignore[dict-item]
            "good",
        )
        # XML DOCTYPE/ENTITY declarations are rejected to prevent entity expansion
        import xml.etree.ElementTree as ET

        with self.assertRaises(ET.ParseError):
            _parse_bing_news_rss('<!DOCTYPE foo [<!ENTITY x "a">]><rss/>', limit=5)

    def test_fetch_webpage_blocks_excessive_redirects_and_invalid_wiki_urls(self) -> None:
        redirect_resp = HttpResponse(302, {"location": "https://example.org/hop"}, b"", "https://example.org/start")
        with patch("app.tools.validate_external_url", return_value="https://example.org/hop"):
            with patch("app.tools.http_request", return_value=redirect_resp):
                res = fetch_webpage("https://example.org/start", use_cache=False)
        self.assertFalse(res["ok"])
        self.assertIn("Too many redirects", res["error"])

        bad_wiki_payload = {
            "title": "Test/Page",
            "extract": "Clean summary text.",
            "content_urls": {"desktop": {"page": "javascript:alert(1)"}},
        }
        with patch("app.tools._http_get_with_retry", return_value=HttpResponse(200, {}, str(bad_wiki_payload).replace("'", '"').encode("utf-8"), "https://en.wikipedia.org")):
            from app.tools import _fetch_wikipedia_summary

            summary = _fetch_wikipedia_summary("Test/Page")
        assert summary is not None
        self.assertTrue(summary["url"].startswith("https://en.wikipedia.org/wiki/"))
        self.assertNotIn("javascript:", summary["url"])

    def test_search_web_errors_timeout_and_cache(self) -> None:
        settings = _sample_settings(gemini_key="test", search_key="bad-key")
        responses = [
            HttpResponse(403, {}, b'{"error": {"message": "API key invalid"}}', "https://www.googleapis.com/customsearch/v1"),
            HttpResponse(429, {}, b"Too Many Requests", "https://www.bing.com/news/search"),
            HttpResponse(503, {}, b"Service Unavailable", "https://api.openalex.org/works"),
        ]
        with patch("app.tools._http_get_with_retry", side_effect=responses):
            res = search_web("India renewable energy", settings, max_results=5, use_cache=False)
        self.assertFalse(res["ok"])
        self.assertIn("HTTP 403", res["error"])
        self.assertIn("HTTP 429", res["error"])
        self.assertIn("HTTP 503", res["error"])
        self.assertNotIn("No matching public web results", res["error"])

        # Timeout test on Wikipedia lookup
        with patch("app.tools._http_get_with_retry", side_effect=urllib.error.URLError("timed out")):
            wiki_res = search_wikipedia("India solar", use_cache=False)
        self.assertFalse(wiki_res["ok"])
        self.assertIn("timed out", wiki_res["error"])

        # Cache hit avoids duplicate HTTP calls (URL-routed to be thread-order independent)
        ok_rss = HttpResponse(
            200,
            {},
            b'<?xml version="1.0"?><rss><channel><item><title>Solar</title><link>https://example.org/s</link><description>D</description></item></channel></rss>',
            "https://www.bing.com/news/search",
        )
        ok_oa = HttpResponse(200, {}, b'{"results": []}', "https://api.openalex.org/works")
        no_cse = _sample_settings(gemini_key="test", search_key="")

        def route_get(url: str, **kwargs):  # type: ignore[no-untyped-def]
            return ok_rss if "bing.com" in url else ok_oa

        with patch("app.tools._http_get_with_retry", side_effect=route_get) as mocked_get:
            first = search_web("Cached Query", no_cse, max_results=4, use_cache=True)
            second = search_web("Cached Query", no_cse, max_results=4, use_cache=True)
        self.assertTrue(first["ok"])
        self.assertEqual(first["results"], second["results"])
        self.assertEqual(mocked_get.call_count, 2)

    def test_gemini_client_retries_and_invalid_json_handling(self) -> None:
        settings = _sample_settings()
        client = GeminiClient(settings)

        # Transient 503 followed by valid fenced JSON succeeds
        transient = HttpResponse(503, {}, b'{"error":{"message":"busy"}}', "https://generativelanguage.googleapis.com")
        success = HttpResponse(
            200,
            {},
            b'{"candidates":[{"content":{"parts":[{"text":"```json\\n{\\"ok\\": true}\\n```"}]}}]}',
            "https://generativelanguage.googleapis.com",
        )
        with patch("app.gemini_client.time.sleep"):
            with patch("app.gemini_client.http_request", side_effect=[transient, success]):
                parsed = client.generate_json(prompt="hi", system_instruction="sys")
        self.assertEqual(parsed, {"ok": True})

        # Invalid JSON raises GeminiError cleanly
        bad_json = HttpResponse(
            200,
            {},
            b'{"candidates":[{"content":{"parts":[{"text":"not-json"}]}}]}',
            "https://generativelanguage.googleapis.com",
        )
        with patch("app.gemini_client.http_request", return_value=bad_json):
            with self.assertRaises(GeminiError):
                client.generate_json(prompt="hi", system_instruction="sys")

        # Missing candidates raises GeminiError
        no_cand = HttpResponse(200, {}, b'{"candidates":[]}', "https://generativelanguage.googleapis.com")
        with patch("app.gemini_client.http_request", return_value=no_cand):
            with self.assertRaises(GeminiError):
                client.generate_json(prompt="hi", system_instruction="sys")

        # Network timeout raises GeminiError after retries
        with patch("app.gemini_client.time.sleep"):
            with patch("app.gemini_client.http_request", side_effect=urllib.error.URLError("timed out")):
                with self.assertRaises(GeminiError):
                    client.generate_json(prompt="hi", system_instruction="sys")


if __name__ == "__main__":
    unittest.main()
