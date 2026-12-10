"""Application configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
_EPHEMERAL_SESSION_SECRET = secrets.token_hex(32)


def _load_dotenv_file(env_path: Path) -> None:
    """Minimal .env parser using stdlib only; preserves already-set OS env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv_file(ROOT_DIR / ".env")


def _is_placeholder(value: str | None) -> bool:
    if not value:
        return True
    return value.strip().lower().startswith("your_")


def _read_first_env(*names: str) -> str:
    for name in names:
        val = os.getenv(name, "").strip().strip('"').strip("'")
        if val and not _is_placeholder(val):
            return val
    for name in names:
        val = os.getenv(name, "").strip().strip('"').strip("'")
        if val:
            return val
    return ""


@dataclass(frozen=True)
class Settings:
    """Immutable server settings."""

    port: int
    host: str
    app_env: str
    gemini_api_key: str
    gemini_model: str
    google_search_api_key: str
    google_search_engine_id: str
    session_secret: str = _EPHEMERAL_SESSION_SECRET
    rate_limit_per_minute: int = 20
    trust_proxy_headers: bool = False

    @property
    def gemini_configured(self) -> bool:
        return not _is_placeholder(self.gemini_api_key)

    @property
    def google_search_configured(self) -> bool:
        return (
            not _is_placeholder(self.google_search_api_key)
            and not _is_placeholder(self.google_search_engine_id)
        )

    @property
    def is_serverless(self) -> bool:
        return os.getenv("VERCEL") == "1"

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production" or self.is_serverless

    @property
    def session_secret_configured(self) -> bool:
        if not self.session_secret or _is_placeholder(self.session_secret):
            return False
        if self.is_production and (
            self.session_secret == _EPHEMERAL_SESSION_SECRET or len(self.session_secret) < 32
        ):
            return False
        return True

    def validate_production_config(self) -> list[str]:
        """Return missing or invalid required production settings."""
        if not self.is_production:
            return []
        errors: list[str] = []
        if not self.session_secret_configured:
            errors.append(
                "ARA_SESSION_SECRET must be set to a random secret of at least 32 characters in production."
            )
        return errors

    def public_config(self) -> dict[str, Any]:
        """Return safe client-side configuration. Never includes server secrets."""
        missing = [] if self.gemini_configured else ["GEMINI_API_KEY"]
        if self.is_production and not self.session_secret_configured:
            missing.append("ARA_SESSION_SECRET")
        serverless = self.is_serverless
        return {
            "appName": "Autonomous Research Assistant",
            "geminiConfigured": self.gemini_configured,
            "googleCustomSearchConfigured": self.google_search_configured,
            "sessionSecurityConfigured": self.session_secret_configured,
            "executionMode": "serverless" if serverless else "persistent",
            "supportsLiveStreaming": not serverless,
            "supportsServerJobLookup": not serverless,
            "missingEnvVars": missing,
        }


def load_settings() -> Settings:
    """Read current environment variables into a Settings instance."""
    _load_dotenv_file(ROOT_DIR / ".env")
    app_env = os.getenv("APP_ENV", "development").strip() or "development"
    is_prod = app_env.lower() == "production" or os.getenv("VERCEL") == "1"
    raw_secret = os.getenv("ARA_SESSION_SECRET", "").strip().strip('"').strip("'")
    if _is_placeholder(raw_secret):
        raw_secret = ""
    session_secret = raw_secret if is_prod else (raw_secret or _EPHEMERAL_SESSION_SECRET)

    trust_proxy_raw = os.getenv("TRUST_PROXY_HEADERS", "").strip().lower()
    trust_proxy_headers = (
        trust_proxy_raw in {"1", "true", "yes"}
        or (os.getenv("VERCEL") == "1" and trust_proxy_raw not in {"0", "false", "no"})
    )

    try:
        rate_limit = max(1, int(os.getenv("RATE_LIMIT_PER_MINUTE", "20")))
    except ValueError:
        rate_limit = 20

    return Settings(
        port=int(os.getenv("PORT", "8080")),
        host=os.getenv("HOST", "0.0.0.0"),
        app_env=app_env,
        gemini_api_key=_read_first_env(
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_API_KEY"
        ),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        google_search_api_key=_read_first_env("GOOGLE_SEARCH_API_KEY"),
        google_search_engine_id=_read_first_env("GOOGLE_SEARCH_ENGINE_ID"),
        session_secret=session_secret,
        rate_limit_per_minute=rate_limit,
        trust_proxy_headers=trust_proxy_headers,
    )
