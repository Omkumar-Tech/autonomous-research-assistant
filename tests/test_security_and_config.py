"""Tests for security validation, SSRF protection, HTML parsing, and config privacy."""

from __future__ import annotations

import unittest
from pathlib import Path

from app.config import ROOT_DIR, Settings
from app.security import (
    SecurityValidationError,
    validate_clarifications,
    validate_external_url,
    validate_research_objective,
)
from app.tools import (
    _parse_bing_news_rss,
    _parse_ddg_results,
    _reconstruct_openalex_abstract,
    extract_html_text,
    search_web,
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
    )


class SecurityAndConfigTests(unittest.TestCase):
    def test_public_config_never_exposes_server_secrets(self) -> None:
        settings = _sample_settings()
        public = settings.public_config()
        serialized = str(public)
        self.assertNotIn("secret-gemini-123", serialized)
        self.assertNotIn("secret-search-456", serialized)
        self.assertTrue(public["geminiConfigured"])

    def test_placeholder_keys_treated_as_unconfigured(self) -> None:
        settings = _sample_settings(gemini_key="your_google_gemini_api_key_here")
        self.assertFalse(settings.gemini_configured)
        public = settings.public_config()
        self.assertIn("GEMINI_API_KEY", public["missingEnvVars"])

    def test_frontend_has_no_firebase_or_api_secrets(self) -> None:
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

    def test_objective_validation(self) -> None:
        cleaned = validate_research_objective("  Renewable   energy in India  ")
        self.assertEqual(cleaned, "Renewable energy in India")

        with self.assertRaises(SecurityValidationError):
            validate_research_objective("short")

        with self.assertRaises(SecurityValidationError):
            validate_research_objective("x" * 2001)

    def test_clarifications_validation(self) -> None:
        res = validate_clarifications({"Scope?": "  India 2024-2026  ", "": "ignored"})
        self.assertEqual(res, {"Scope?": "India 2024-2026"})

    def test_ssrf_blocks_internal_targets(self) -> None:
        unsafe_urls = [
            "http://127.0.0.1:8080/admin",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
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

    def test_ddg_parser_unwraps_redirects_and_filters_unsafe(self) -> None:
        sample_html = """
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fmnre.gov.in%2Fsolar">MNRE Solar</a>
        <div class="result__snippet">Official ministry data.</div>
        <a class="result__a" href="http://127.0.0.1/secret">Localhost Trap</a>
        <div class="result__snippet">Should be skipped.</div>
        """
        results = _parse_ddg_results(sample_html, limit=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["url"], "https://mnre.gov.in/solar")
        self.assertEqual(results[0]["title"], "MNRE Solar")

    def test_bing_news_rss_unwraps_urls_and_filters_unsafe(self) -> None:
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
        results = _parse_bing_news_rss(rss, limit=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "India Solar Surge")
        self.assertEqual(results[0]["url"], "https://example.org/india-solar")
        self.assertEqual(results[0]["snippet"], "Installed capacity crossed 100 GW.")

    def test_openalex_abstract_reconstruction(self) -> None:
        inv = {"Solar": [0], "energy": [1], "grows": [2], "fast": [3]}
        self.assertEqual(_reconstruct_openalex_abstract(inv), "Solar energy grows fast")

    def test_search_web_surfaces_http_and_auth_errors_instead_of_no_results(self) -> None:
        from unittest.mock import patch
        from app.http_utils import HttpResponse

        settings = _sample_settings(gemini_key="test", search_key="bad-key")
        responses = [
            HttpResponse(403, {}, b'{"error": {"message": "API key invalid"}}', "https://www.googleapis.com/customsearch/v1"),
            HttpResponse(429, {}, b"Too Many Requests", "https://www.bing.com/news/search"),
            HttpResponse(503, {}, b"Service Unavailable", "https://api.openalex.org/works"),
        ]
        with patch("app.tools._http_get_with_retry", side_effect=responses):
            res = search_web("India renewable energy", settings, max_results=5)

        self.assertFalse(res["ok"])
        self.assertEqual(res["results"], [])
        self.assertIn("HTTP 403", res["error"])
        self.assertIn("HTTP 429", res["error"])
        self.assertIn("HTTP 503", res["error"])
        self.assertNotIn("No matching public web results", res["error"])


if __name__ == "__main__":
    unittest.main()
