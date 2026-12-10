"""Security helpers: input validation, SSRF protection, signed session ownership, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import socket
import threading
import time
from collections import deque
from http.cookies import SimpleCookie
from urllib.parse import urlparse

MAX_OBJECTIVE_LENGTH = 2000
MIN_OBJECTIVE_LENGTH = 8
MAX_URL_LENGTH = 2048
BLOCKED_HOSTNAMES = {"localhost", "metadata.google.internal", "metadata"}
SESSION_COOKIE_NAME = "ara_sid"
_KEY_PATTERN = re.compile(r"(AIza[0-9A-Za-z_-]{20,}|AQ\.[0-9A-Za-z_-]{20,})")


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


def sanitize_error_message(message: str) -> str:
    """Redact accidental API keys or overly verbose internals from error responses."""
    redacted = _KEY_PATTERN.sub("[REDACTED_KEY]", str(message))
    return redacted[:400]


def is_public_ip(ip_str: str) -> bool:
    """Return True only when ip_str is a globally routable public IP address."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
        and not getattr(ip_obj, "is_site_local", False)
    )


def _is_public_ip(ip_str: str) -> bool:
    return is_public_ip(ip_str)


def validate_external_url(
    url: str, resolve_dns: bool = True, resolved_ips: list[str] | None = None
) -> str:
    """Ensure a URL is a safe public HTTP(S) target, rejecting non-global IPs and recording DNS IPs."""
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
    if "%" in hostname or any(ch.isspace() for ch in hostname):
        raise SecurityValidationError("Blocked invalid hostname syntax.")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal", ".localhost")):
        raise SecurityValidationError(f"Blocked internal hostname: {hostname}")

    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if not is_public_ip(hostname):
            raise SecurityValidationError(f"Blocked non-public IP address: {hostname}")
        if resolved_ips is not None:
            resolved_ips.append(str(ip_obj))
        return trimmed

    if resolve_dns:
        try:
            addr_info = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise SecurityValidationError(f"Could not resolve hostname '{hostname}': {exc}") from exc

        ordered_ips: list[str] = []
        seen_ips: set[str] = set()
        for info in addr_info:
            if not info[4]:
                continue
            ip_val = str(info[4][0]).split("%", 1)[0]
            if not is_public_ip(ip_val):
                raise SecurityValidationError(
                    f"Hostname '{hostname}' resolves to a non-public IP address."
                )
            if ip_val not in seen_ips:
                seen_ips.add(ip_val)
                ordered_ips.append(ip_val)

        if not ordered_ips:
            raise SecurityValidationError(
                f"Hostname '{hostname}' resolved to no usable public IP addresses."
            )
        if resolved_ips is not None:
            resolved_ips.extend(ordered_ips)

    return trimmed


def generate_client_id() -> str:
    """Generate a random opaque browser session identifier."""
    return f"usr_{secrets.token_hex(12)}"


def sign_client_id(client_id: str, secret: str) -> str:
    """Sign a client_id with HMAC-SHA256 for HttpOnly cookie integrity."""
    if not secret:
        raise ValueError("Session signing secret must not be empty.")
    sig = hmac.new(secret.encode("utf-8"), client_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{client_id}.{sig}"


def verify_signed_client_cookie(cookie_header: str, secret: str) -> str | None:
    """Extract and verify the signed ara_sid cookie value, returning client_id or None."""
    if not cookie_header or not secret:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001
        return None
    morsel = jar.get(SESSION_COOKIE_NAME)
    if not morsel or "." not in morsel.value:
        return None
    client_id, provided_sig = morsel.value.rsplit(".", 1)
    if not client_id.startswith("usr_") or len(client_id) > 64:
        return None
    expected_sig = hmac.new(
        secret.encode("utf-8"), client_id.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if hmac.compare_digest(provided_sig, expected_sig):
        return client_id
    return None


def generate_job_token() -> str:
    """Generate a high-entropy per-job bearer capability token."""
    return secrets.token_urlsafe(24)


def hash_job_token(token: str) -> str:
    """Return SHA-256 digest of a job token for constant-time verification."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_job_token(token: str, expected_hash: str) -> bool:
    """Constant-time comparison of a presented job token against its stored hash."""
    if not token or not expected_hash:
        return False
    return hmac.compare_digest(hash_job_token(token), expected_hash)


def is_same_origin(
    origin_header: str,
    host_header: str,
    forwarded_host_header: str = "",
    *,
    trust_forwarded_host: bool = False,
    referer_header: str = "",
    sec_fetch_site: str = "",
) -> bool:
    """Verify state-changing requests originate from an allowed host (trusting proxy headers only when enabled)."""
    if sec_fetch_site and sec_fetch_site.strip().lower() == "cross-site":
        return False

    candidate_hosts = [host_header]
    if trust_forwarded_host and forwarded_host_header:
        candidate_hosts.append(forwarded_host_header)

    allowed_hosts = {
        h.split(",")[0].strip().lower()
        for h in candidate_hosts
        if h and h.strip()
    }

    source_header = origin_header.strip() if origin_header else ""
    if not source_header and referer_header:
        source_header = referer_header.strip()

    if not source_header:
        return True
    if not allowed_hosts:
        return False

    parsed = urlparse(source_header)
    return (
        parsed.scheme.lower() in {"http", "https"}
        and parsed.netloc.lower() in allowed_hosts
    )


def extract_client_ip(
    remote_addr: str, forwarded_for: str = "", *, trust_proxy_headers: bool = False
) -> str:
    """Extract caller IP, trusting X-Forwarded-For only when behind a configured trusted proxy."""
    if trust_proxy_headers and forwarded_for:
        first_hop = forwarded_for.split(",")[0].strip()
        try:
            return str(ipaddress.ip_address(first_hop))
        except ValueError:
            pass
    return remote_addr or "local"


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter with bounded bucket eviction."""

    def __init__(self, max_requests: int = 20, window_seconds: float = 60.0, max_keys: int = 2048) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1.0, window_seconds)
        self.max_keys = max_keys
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, cost: int = 1) -> tuple[bool, int]:
        """Check whether key may proceed; returns (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_keys:
                    self._prune_stale(cutoff)
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) + cost > self.max_requests:
                retry_after = max(1, int(bucket[0] + self.window_seconds - now) + 1) if bucket else 1
                return False, retry_after

            for _ in range(cost):
                bucket.append(now)
            return True, 0

    def _prune_stale(self, cutoff: float) -> None:
        stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
        for k in stale:
            del self._buckets[k]
        if len(self._buckets) >= self.max_keys:
            # Drop oldest arbitrary entries if still full
            for k in list(self._buckets)[: max(1, self.max_keys // 4)]:
                del self._buckets[k]
