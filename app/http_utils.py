"""Lightweight HTTP client helpers using the Python standard library."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from app.security import SecurityValidationError, is_public_ip

DEFAULT_SSL_CONTEXT = ssl.create_default_context()


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response container."""

    status_code: int
    headers: dict[str, str]
    body: bytes
    url: str

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")

    def json(self) -> Any:
        return json.loads(self.text())


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent automatic redirects so SSRF validation can check every hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _connect_pinned_socket(
    pinned_ips: tuple[str, ...],
    port: int,
    timeout: float | None,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Open TCP socket strictly to pre-validated public IP literals (zero secondary DNS)."""
    last_exc: OSError | None = None
    for ip in pinned_ips:
        if not is_public_ip(ip):
            raise SecurityValidationError(f"Blocked non-public pinned IP address: {ip}")
        try:
            addr_list = socket.getaddrinfo(
                ip, port, 0, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST
            )
        except OSError as exc:
            last_exc = exc
            continue
        for af, socktype, proto, _, sockaddr in addr_list:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(af, socktype, proto)
                if timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                    sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                last_exc = exc
                if sock is not None:
                    sock.close()
    if last_exc is not None:
        raise last_exc
    raise OSError("No pinned IP addresses available to connect.")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, *, pinned_ips: tuple[str, ...], **kwargs: Any) -> None:
        self._pinned_ips = pinned_ips
        super().__init__(host, **kwargs)

    def connect(self) -> None:
        self.sock = _connect_pinned_socket(
            self._pinned_ips, self.port, self.timeout, self.source_address
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, *, pinned_ips: tuple[str, ...], **kwargs: Any) -> None:
        self._pinned_ips = pinned_ips
        super().__init__(host, **kwargs)

    def connect(self) -> None:
        raw_sock = _connect_pinned_socket(
            self._pinned_ips, self.port, self.timeout, self.source_address
        )
        server_hostname = self._tunnel_host if getattr(self, "_tunnel_host", None) else self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_ips: tuple[str, ...]) -> None:
        super().__init__()
        self._pinned_ips = pinned_ips

    def http_open(self, req: urllib.request.Request) -> Any:
        pinned = self._pinned_ips
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPConnection(host, pinned_ips=pinned, **kwargs),
            req,
        )


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ips: tuple[str, ...], *, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self._pinned_ips = pinned_ips

    def https_open(self, req: urllib.request.Request) -> Any:
        pinned = self._pinned_ips
        return self.do_open(
            lambda host, **kwargs: _PinnedHTTPSConnection(host, pinned_ips=pinned, **kwargs),
            req,
            context=self._context,
        )


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: Any | None = None,
    form_body: dict[str, Any] | None = None,
    timeout: float = 12.0,
    max_bytes: int = 1_000_000,
    follow_redirects: bool = True,
    pinned_ips: tuple[str, ...] | None = None,
) -> HttpResponse:
    """Execute a synchronous HTTP(S) request and return an HttpResponse."""
    target_url = url
    if params:
        query_str = urllib.parse.urlencode(params)
        separator = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{separator}{query_str}"

    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

    request = urllib.request.Request(
        target_url,
        data=data,
        headers=req_headers,
        method=method.upper(),
    )

    if pinned_ips:
        handlers: list[urllib.request.BaseHandler] = [
            _PinnedHTTPHandler(pinned_ips),
            _PinnedHTTPSHandler(pinned_ips, context=DEFAULT_SSL_CONTEXT),
        ]
    else:
        handlers = [
            urllib.request.HTTPSHandler(context=DEFAULT_SSL_CONTEXT),
        ]
    if not follow_redirects:
        handlers.append(_NoRedirectHandler())
    opener = urllib.request.build_opener(*handlers)

    try:
        with opener.open(request, timeout=timeout) as resp:
            raw = resp.read(max_bytes)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(
                status_code=resp.status,
                headers=resp_headers,
                body=raw,
                url=resp.geturl(),
            )
    except urllib.error.HTTPError as err:
        raw = err.read(max_bytes) if err.fp else b""
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return HttpResponse(
            status_code=err.code,
            headers=resp_headers,
            body=raw,
            url=err.geturl() or target_url,
        )
