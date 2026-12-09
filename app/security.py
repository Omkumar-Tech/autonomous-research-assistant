"""Security helpers: input validation, SSRF protection, and Firebase ID token verification."""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.config import Settings
from app.http_utils import http_request

MAX_OBJECTIVE_LENGTH = 2000
MIN_OBJECTIVE_LENGTH = 8
MAX_URL_LENGTH = 2048
BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal", "metadata"}


class SecurityValidationError(ValueError):
    """Raised when user input or external URL fails security checks."""


class AuthError(Exception):
    """Raised when authentication fails or is unconfigured."""

    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified Firebase user identity."""

    uid: str
    email: str
    email_verified: bool = False


def validate_research_objective(objective: str) -> str:
    """Validate and normalize a user research objective."""
    if not isinstance(objective, str):
        raise SecurityValidationError("Research objective must be a text string.")
    cleaned = " ".join(objective.strip().split())
    if len(cleaned) < MIN_OBJECTIVE_LENGTH:
        raise SecurityValidationError(
            f"Please enter a clearer research objective (at least {MIN_OBJECTIVE_LENGTH} characters)."
        )
    if len(cleaned) > MAX_OBJECTIVE_LENGTH:
        raise SecurityValidationError(
            f"Research objective must be {MAX_OBJECTIVE_LENGTH} characters or fewer."
        )
    return cleaned


def validate_clarifications(clarifications: dict[str, str] | None) -> dict[str, str]:
    """Validate optional user clarification answers."""
    if not clarifications:
        return {}
    if not isinstance(clarifications, dict) or len(clarifications) > 10:
        raise SecurityValidationError("Invalid clarification payload.")
    sanitized: dict[str, str] = {}
    for key, value in clarifications.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        k = key.strip()[:120]
        v = " ".join(value.strip().split())[:500]
        if k and v:
            sanitized[k] = v
    return sanitized


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_external_url(url: str, resolve_dns: bool = True) -> str:
    """Ensure a URL is a safe public HTTP(S) target and block SSRF destinations."""
    if not isinstance(url, str):
        raise SecurityValidationError("URL must be a string.")
    trimmed = url.strip()
    if not trimmed or len(trimmed) > MAX_URL_LENGTH:
        raise SecurityValidationError("URL is empty or exceeds maximum length.")

    parsed = urlparse(trimmed)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise SecurityValidationError("Only http and https URLs are permitted.")
    if not parsed.netloc or not parsed.hostname:
        raise SecurityValidationError("URL must include a valid hostname.")
    if parsed.username or parsed.password:
        raise SecurityValidationError("URL credentials are not permitted.")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal", ".localhost")):
        raise SecurityValidationError(f"Blocked internal hostname: {hostname}")

    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if not _is_public_ip(hostname):
            raise SecurityValidationError(f"Blocked non-public IP address: {hostname}")
        return trimmed

    if resolve_dns:
        try:
            addr_info = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise SecurityValidationError(f"Could not resolve hostname '{hostname}': {exc}") from exc

        resolved_ips = {info[4][0] for info in addr_info if info[4]}
        if not resolved_ips or any(not _is_public_ip(ip) for ip in resolved_ips):
            raise SecurityValidationError(
                f"Hostname '{hostname}' resolves to a non-public IP address."
            )

    return trimmed


def verify_firebase_id_token(id_token: str, settings: Settings) -> AuthenticatedUser:
    """Verify a Firebase Auth ID token using Firebase Identity Toolkit lookup."""
    if not settings.firebase_configured:
        raise AuthError(
            "Firebase Authentication is not configured on the server. Set FIREBASE_* variables in .env.",
            status_code=503,
        )
    if not id_token or len(id_token) > 8192:
        raise AuthError("Missing or malformed Firebase ID token.", status_code=401)

    endpoint = (
        "https://identitytoolkit.googleapis.com/v1/accounts:lookup"
        f"?key={settings.firebase_web_api_key}"
    )
    try:
        response = http_request("POST", endpoint, json_body={"idToken": id_token}, timeout=10.0)
    except (urllib.error.URLError, OSError) as exc:
        raise AuthError(f"Unable to reach Firebase Auth verification service: {exc}", 503) from exc

    if response.status_code != 200:
        raise AuthError("Invalid or expired authentication session. Please log in again.", 401)

    payload: dict[str, Any] = response.json()
    users = payload.get("users") or []
    if not users:
        raise AuthError("Authenticated user record not found.", 401)

    user = users[0]
    uid = user.get("localId", "")
    email = user.get("email", "")
    if not uid:
        raise AuthError("Invalid user identity in Firebase token.", 401)

    return AuthenticatedUser(
        uid=uid,
        email=email,
        email_verified=bool(user.get("emailVerified", False)),
    )
