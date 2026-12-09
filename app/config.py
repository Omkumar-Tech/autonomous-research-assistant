"""Application configuration loaded strictly from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent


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


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _is_placeholder(value: str | None) -> bool:
    if not value:
        return True
    lowered = value.strip().lower()
    return lowered.startswith("your_") or lowered in {
        "your-project-id",
        "your-project-id.firebaseapp.com",
        "your-project-id.appspot.com",
    }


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
    firebase_web_api_key: str
    firebase_auth_domain: str
    firebase_project_id: str
    firebase_storage_bucket: str
    firebase_messaging_sender_id: str
    firebase_app_id: str
    firebase_enable_google_signin: bool
    firebase_measurement_id: str = ""

    @property
    def gemini_configured(self) -> bool:
        return not _is_placeholder(self.gemini_api_key)

    @property
    def firebase_configured(self) -> bool:
        return (
            not _is_placeholder(self.firebase_web_api_key)
            and not _is_placeholder(self.firebase_auth_domain)
            and not _is_placeholder(self.firebase_project_id)
            and not _is_placeholder(self.firebase_app_id)
        )

    @property
    def google_search_configured(self) -> bool:
        return (
            not _is_placeholder(self.google_search_api_key)
            and not _is_placeholder(self.google_search_engine_id)
        )

    def public_config(self) -> dict[str, Any]:
        """Return safe client-side configuration. Never includes server secrets."""
        firebase_config: dict[str, str] | None = None
        if self.firebase_configured:
            firebase_config = {
                "apiKey": self.firebase_web_api_key,
                "authDomain": self.firebase_auth_domain,
                "projectId": self.firebase_project_id,
                "storageBucket": self.firebase_storage_bucket,
                "messagingSenderId": self.firebase_messaging_sender_id,
                "appId": self.firebase_app_id,
            }
            if not _is_placeholder(self.firebase_measurement_id):
                firebase_config["measurementId"] = self.firebase_measurement_id

        missing: list[str] = []
        if not self.firebase_configured:
            missing.extend(
                [
                    "FIREBASE_WEB_API_KEY",
                    "FIREBASE_AUTH_DOMAIN",
                    "FIREBASE_PROJECT_ID",
                    "FIREBASE_APP_ID",
                ]
            )
        if not self.gemini_configured:
            missing.append("GEMINI_API_KEY")

        return {
            "appName": "Autonomous Research Assistant",
            "firebaseConfigured": self.firebase_configured,
            "firebaseConfig": firebase_config,
            "googleSignInEnabled": self.firebase_configured and self.firebase_enable_google_signin,
            "geminiConfigured": self.gemini_configured,
            "googleCustomSearchConfigured": self.google_search_configured,
            "missingEnvVars": missing,
        }


def load_settings() -> Settings:
    """Read current environment variables into a Settings instance."""
    _load_dotenv_file(ROOT_DIR / ".env")
    return Settings(
        port=int(os.getenv("PORT", "8080")),
        host=os.getenv("HOST", "0.0.0.0"),
        app_env=os.getenv("APP_ENV", "development"),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        google_search_api_key=os.getenv("GOOGLE_SEARCH_API_KEY", "").strip(),
        google_search_engine_id=os.getenv("GOOGLE_SEARCH_ENGINE_ID", "").strip(),
        firebase_web_api_key=os.getenv("FIREBASE_WEB_API_KEY", "").strip(),
        firebase_auth_domain=os.getenv("FIREBASE_AUTH_DOMAIN", "").strip(),
        firebase_project_id=os.getenv("FIREBASE_PROJECT_ID", "").strip(),
        firebase_storage_bucket=os.getenv("FIREBASE_STORAGE_BUCKET", "").strip(),
        firebase_messaging_sender_id=os.getenv("FIREBASE_MESSAGING_SENDER_ID", "").strip(),
        firebase_app_id=os.getenv("FIREBASE_APP_ID", "").strip(),
        firebase_enable_google_signin=_parse_bool(
            os.getenv("FIREBASE_ENABLE_GOOGLE_SIGNIN"), default=False
        ),
        firebase_measurement_id=os.getenv("FIREBASE_MEASUREMENT_ID", "").strip(),
    )
