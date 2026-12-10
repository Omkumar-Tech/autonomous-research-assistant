"""Google Gemini API client using REST (supports structured JSON generation and safe retries)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
from typing import Any

from app.config import Settings
from app.http_utils import http_request
from app.security import sanitize_error_message


class GeminiError(Exception):
    """Raised when the Gemini API is unconfigured or returns an error."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(sanitize_error_message(message))
        self.status_code = status_code


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class GeminiClient:
    """Thin, testable wrapper over the Google Gemini generateContent REST API."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def configured(self) -> bool:
        return self.settings.gemini_configured

    def generate_content(
        self,
        *,
        contents: list[dict[str, Any]],
        system_instruction: str | None = None,
        response_mime_type: str | None = None,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Call Gemini generateContent endpoint with bounded retry on transient 429/503/network errors."""
        if not self.configured:
            raise GeminiError(
                "GEMINI_API_KEY is not configured. Add a valid key to server environment variables.",
                status_code=503,
            )

        url = f"{self.BASE_URL}/{self.settings.gemini_model}:generateContent"
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if response_mime_type:
            payload["generationConfig"]["responseMimeType"] = response_mime_type

        is_serverless = os.getenv("VERCEL") == "1"
        max_attempts = 2 if is_serverless else 3
        req_timeout = 18.0 if is_serverless else 35.0
        resp = None
        for attempt in range(max_attempts):
            try:
                resp = http_request(
                    "POST",
                    url,
                    headers={"x-goog-api-key": self.settings.gemini_api_key},
                    json_body=payload,
                    timeout=req_timeout,
                    max_bytes=2_000_000,
                )
            except (urllib.error.URLError, OSError) as exc:
                if attempt + 1 < max_attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise GeminiError(f"Failed to reach Gemini API: {exc}", status_code=502) from exc

            if resp.status_code in {429, 503} and attempt + 1 < max_attempts:
                time.sleep(2.0 * (attempt + 1))
                continue
            break

        assert resp is not None

        if resp.status_code != 200:
            detail = resp.text()[:400]
            try:
                err_json = resp.json()
                detail = err_json.get("error", {}).get("message", detail)
            except ValueError:
                pass
            code = 503 if resp.status_code in {401, 403, 429} else 502
            raise GeminiError(f"Gemini API error ({resp.status_code}): {detail}", status_code=code)

        try:
            data = resp.json()
        except ValueError as exc:
            raise GeminiError(f"Gemini returned malformed JSON response: {exc}") from exc
        if not isinstance(data, dict):
            raise GeminiError("Gemini response payload was not a JSON object.")
        return data

    def generate_json(
        self,
        *,
        prompt: str,
        system_instruction: str,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Request structured JSON output from Gemini and parse it safely."""
        raw_response = self.generate_content(
            contents=[{"role": "user", "parts": [{"text": prompt}]}],
            system_instruction=system_instruction,
            response_mime_type="application/json",
            temperature=temperature,
        )
        text = self.extract_text(raw_response)
        cleaned = _strip_json_fences(text)
        try:
            parsed = json.loads(cleaned)
        except ValueError as exc:
            raise GeminiError(f"Gemini returned invalid JSON output: {exc}") from exc
        if not isinstance(parsed, dict):
            raise GeminiError("Gemini JSON output was not a JSON object.")
        return parsed

    @staticmethod
    def extract_text(response: dict[str, Any]) -> str:
        """Extract concatenated text parts from the first Gemini candidate."""
        candidates = response.get("candidates") or []
        if not candidates:
            raise GeminiError("Gemini returned no candidate responses.")
        parts = candidates[0].get("content", {}).get("parts") or []
        texts = [p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p]
        return "\n".join(t for t in texts if t).strip()
