"""Lightweight HTTP client helpers using the Python standard library."""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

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

    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.HTTPSHandler(context=DEFAULT_SSL_CONTEXT)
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
