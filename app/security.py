"""Security helpers: input validation and SSRF protection."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

MAX_OBJECTIVE_LENGTH = 2000
MIN_OBJECTIVE_LENGTH = 8
MAX_URL_LENGTH = 2048
BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal", "metadata"}


class SecurityValidationError(ValueError):
    """Raised when user input or external URL fails security checks."""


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
