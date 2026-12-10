"""Real external research tools with SSRF protection, TTL caching, concurrency, and explicit errors."""

from __future__ import annotations

import copy
import html
import json
import re
import threading
import time
import urllib.error
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

from app.config import Settings
from app.http_utils import HttpResponse, http_request
from app.security import SecurityValidationError, validate_external_url

USER_AGENT = "AutonomousResearchAssistant/1.0 (+https://github.com)"
MAX_RESPONSE_BYTES = 350_000
MAX_EXCERPT_CHARS = 4500


class _ToolCache:
    """Thread-safe bounded LRU+TTL cache for external search/fetch responses."""

    def __init__(self, max_entries: int = 128, ttl_seconds: float = 300.0) -> None:
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._store: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> dict[str, Any] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, payload = entry
            if now >= expires_at:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return copy.deepcopy(payload)

    def set(self, key: str, payload: dict[str, Any]) -> None:
        if not payload.get("ok"):
            return
        now = time.monotonic()
        with self._lock:
            self._store[key] = (now + self.ttl_seconds, copy.deepcopy(payload))
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_TOOL_CACHE = _ToolCache()


def clear_tool_cache() -> None:
    """Clear the shared tool response cache (primarily for tests)."""
    _TOOL_CACHE.clear()


class _ReadableTextParser(HTMLParser):
    """Lightweight HTML-to-text extractor that skips scripts, styles, and nav noise."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "iframe"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self.SKIP_TAGS:
            self._skip_depth += 1
        elif lower == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower == "title":
            self._in_title = False
        elif lower in {"p", "div", "li", "h1", "h2", "h3", "h4", "br", "tr"}:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned)


def extract_html_text(raw_html: str) -> tuple[str, str]:
    """Extract (title, readable_text) from an HTML document."""
    parser = _ReadableTextParser()
    parser.feed(raw_html)
    parser.close()
    title = " ".join(parser.title_parts).strip()
    body = re.sub(r"\n{2,}", "\n", " ".join(parser.text_parts).replace(" \n ", "\n")).strip()
    return title[:300], body[:MAX_EXCERPT_CHARS]


def _unwrap_ddg_url(href: str) -> str:
    """Resolve DuckDuckGo redirect links into their real destination URLs."""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in (parsed.hostname or "") and parsed.path.startswith("/l/"):
        uddg = parse_qs(parsed.query).get("uddg")
        if uddg:
            return unquote(uddg[0])
    return href


def _parse_ddg_results(raw_html: str, limit: int) -> list[dict[str, str]]:
    """Parse DuckDuckGo HTML search results without external dependencies."""
    link_pattern = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    snippet_pattern = re.compile(
        r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
        re.IGNORECASE | re.DOTALL,
    )
    tag_strip = re.compile(r"<[^>]+>")

    links = link_pattern.findall(raw_html)
    snippets = snippet_pattern.findall(raw_html)
    results: list[dict[str, str]] = []

    for idx, (href, raw_title) in enumerate(links):
        if len(results) >= limit:
            break
        target_url = _unwrap_ddg_url(html.unescape(href).strip())
        try:
            safe_url = validate_external_url(target_url, resolve_dns=False)
        except SecurityValidationError:
            continue
        title = " ".join(html.unescape(tag_strip.sub("", raw_title)).split())
        snippet = ""
        if idx < len(snippets):
            snippet = " ".join(html.unescape(tag_strip.sub("", snippets[idx])).split())
        if title and safe_url:
            results.append({"title": title, "url": safe_url, "snippet": snippet})
    return results


def _http_get_with_retry(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 10.0,
    max_attempts: int = 2,
) -> HttpResponse:
    """Perform a GET request with bounded retry on transient 429/5xx/network errors."""
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            resp = http_request(
                "GET",
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
            if resp.status_code in {429, 500, 502, 503, 504} and attempt + 1 < max_attempts:
                time.sleep(0.8 * (attempt + 1))
                continue
            return resp
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _unwrap_bing_news_url(link: str) -> str:
    """Extract the real destination URL from Bing News RSS apiclick links."""
    parsed = urlparse(link.strip())
    if "bing.com" in (parsed.hostname or "") and "url" in parse_qs(parsed.query):
        target = parse_qs(parsed.query)["url"][0]
        return unquote(target)
    return link.strip()


def _parse_bing_news_rss(raw_xml: str, limit: int) -> list[dict[str, str]]:
    """Parse Bing News RSS XML into verified title/url/snippet records."""
    if "<!entity" in raw_xml[:2000].lower() or "<!doctype" in raw_xml[:2000].lower():
        raise ET.ParseError("Unsafe XML DTD/entity declaration rejected.")
    root = ET.fromstring(raw_xml)
    tag_strip = re.compile(r"<[^>]+>")
    results: list[dict[str, str]] = []
    for item in root.findall(".//item"):
        if len(results) >= limit:
            break
        raw_title = item.findtext("title") or ""
        raw_link = item.findtext("link") or ""
        raw_desc = item.findtext("description") or ""
        target_url = _unwrap_bing_news_url(html.unescape(raw_link))
        try:
            safe_url = validate_external_url(target_url, resolve_dns=False)
        except SecurityValidationError:
            continue
        title = " ".join(html.unescape(tag_strip.sub("", raw_title)).split())
        snippet = " ".join(html.unescape(tag_strip.sub("", raw_desc)).split())[:400]
        if title and safe_url:
            results.append({"title": title, "url": safe_url, "snippet": snippet})
    return results


def _reconstruct_openalex_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positions: dict[int, str] = {}
    for word, indices in inverted_index.items():
        if isinstance(indices, list):
            for idx in indices:
                if isinstance(idx, int) and idx >= 0:
                    positions[idx] = str(word)
    return " ".join(positions[i] for i in sorted(positions))[:450]


def _search_google_custom(
    query: str, settings: Settings, limit: int
) -> tuple[list[dict[str, str]], str | None]:
    try:
        resp = _http_get_with_retry(
            "https://www.googleapis.com/customsearch/v1",
            params={
                "key": settings.google_search_api_key,
                "cx": settings.google_search_engine_id,
                "q": query,
                "num": limit,
            },
            timeout=10.0,
        )
    except (urllib.error.URLError, OSError) as exc:
        return [], f"Google Custom Search request failed: {exc}"

    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except ValueError:
            detail = resp.text()[:200]
        if resp.status_code in {401, 403}:
            return [], f"Google Custom Search authentication/permission error (HTTP {resp.status_code}): {detail}"
        if resp.status_code == 429:
            return [], f"Google Custom Search rate limit exceeded (HTTP 429): {detail}"
        return [], f"Google Custom Search returned HTTP {resp.status_code}: {detail}"

    try:
        payload = resp.json()
    except ValueError as exc:
        return [], f"Google Custom Search returned invalid JSON: {exc}"

    results: list[dict[str, str]] = []
    for item in payload.get("items") or []:
        link = item.get("link", "")
        try:
            safe_url = validate_external_url(link, resolve_dns=False)
        except SecurityValidationError:
            continue
        results.append(
            {
                "title": str(item.get("title", "")).strip() or safe_url,
                "url": safe_url,
                "snippet": str(item.get("snippet", "")).strip(),
            }
        )
    return results, None


def _search_bing_news(query: str, limit: int) -> tuple[list[dict[str, str]], str | None]:
    try:
        resp = _http_get_with_retry(
            "https://www.bing.com/news/search",
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            params={"q": query, "format": "rss"},
            timeout=10.0,
        )
    except (urllib.error.URLError, OSError) as exc:
        return [], f"Bing News RSS request failed: {exc}"

    if resp.status_code != 200:
        return [], f"Bing News RSS returned HTTP {resp.status_code}."

    try:
        results = _parse_bing_news_rss(resp.text(), limit)
        return results, None
    except ET.ParseError as exc:
        return [], f"Bing News RSS returned invalid XML: {exc}"


def _search_openalex(query: str, limit: int) -> tuple[list[dict[str, str]], str | None]:
    try:
        resp = _http_get_with_retry(
            "https://api.openalex.org/works",
            headers={"User-Agent": USER_AGENT},
            params={"search": query, "per-page": limit},
            timeout=10.0,
        )
    except (urllib.error.URLError, OSError) as exc:
        return [], f"OpenAlex search request failed: {exc}"

    if resp.status_code == 429:
        return [], "OpenAlex rate limit exceeded (HTTP 429)."
    if resp.status_code != 200:
        return [], f"OpenAlex returned HTTP {resp.status_code}."

    try:
        payload = resp.json()
    except ValueError as exc:
        return [], f"OpenAlex returned invalid JSON: {exc}"

    results: list[dict[str, str]] = []
    for work in payload.get("results") or []:
        raw_url = (
            (work.get("primary_location") or {}).get("landing_page_url")
            or work.get("doi")
            or work.get("id")
            or ""
        )
        try:
            safe_url = validate_external_url(raw_url, resolve_dns=False)
        except SecurityValidationError:
            continue
        title = str(work.get("title") or "").strip()
        if not title:
            continue
        abstract = _reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
        year = work.get("publication_year")
        venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name")
        meta_prefix = f"[{year}] " if year else ""
        if not abstract and venue:
            abstract = f"Published in {venue}."
        results.append(
            {
                "title": title,
                "url": safe_url,
                "snippet": f"{meta_prefix}{abstract}".strip(),
            }
        )
    return results[:limit], None


def search_web(
    query: str, settings: Settings, max_results: int = 5, use_cache: bool = True
) -> dict[str, Any]:
    """Search public web sources concurrently via configured providers and public feeds."""
    cleaned_query = " ".join(query.strip().split())[:300]
    if not cleaned_query:
        return {"ok": False, "tool": "web_search", "query": query, "error": "Empty search query.", "results": []}

    limit = max(1, min(max_results, 8))
    cache_key = f"web:{int(settings.google_search_configured)}:{limit}:{cleaned_query.lower()}"
    if use_cache:
        cached = _TOOL_CACHE.get(cache_key)
        if cached is not None:
            return cached

    provider_errors: list[str] = []
    providers_used: list[str] = []
    merged: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _extend(items: list[dict[str, str]], provider_name: str) -> None:
        added = 0
        for item in items:
            if len(merged) >= limit:
                break
            url = item.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                merged.append(item)
                added += 1
        if added > 0 and provider_name not in providers_used:
            providers_used.append(provider_name)

    if settings.google_search_configured:
        gcs_results, gcs_err = _search_google_custom(cleaned_query, settings, limit)
        if gcs_err:
            provider_errors.append(gcs_err)
        elif gcs_results:
            _extend(gcs_results, "google_custom_search")
            payload = {
                "ok": True,
                "tool": "web_search",
                "provider": "google_custom_search",
                "query": cleaned_query,
                "results": merged,
                "error": None,
            }
            if use_cache:
                _TOOL_CACHE.set(cache_key, payload)
            return payload

    # Run Bing News RSS and OpenAlex concurrently to reduce search latency.
    bing_limit = max(2, (limit + 1) // 2) if limit > 2 else limit
    with ThreadPoolExecutor(max_workers=2) as pool:
        bing_future = pool.submit(_search_bing_news, cleaned_query, bing_limit)
        oa_future = pool.submit(_search_openalex, cleaned_query, limit)
        bing_results, bing_err = bing_future.result()
        oa_results, oa_err = oa_future.result()

    if bing_err:
        provider_errors.append(bing_err)
    else:
        _extend(bing_results, "bing_news_rss")

    if oa_err:
        provider_errors.append(oa_err)
    else:
        _extend(oa_results, "openalex")

    if merged:
        payload = {
            "ok": True,
            "tool": "web_search",
            "provider": "+".join(providers_used),
            "query": cleaned_query,
            "results": merged,
            "warnings": provider_errors if provider_errors else [],
            "error": None,
        }
        if use_cache:
            _TOOL_CACHE.set(cache_key, payload)
        return payload

    if provider_errors:
        return {
            "ok": False,
            "tool": "web_search",
            "provider": "multi_public_search",
            "query": cleaned_query,
            "results": [],
            "error": "; ".join(provider_errors),
        }

    return {
        "ok": False,
        "tool": "web_search",
        "provider": "multi_public_search",
        "query": cleaned_query,
        "results": [],
        "error": "No matching public web results found for this query.",
    }


def _fetch_wikipedia_summary(title: str) -> dict[str, str] | None:
    encoded = quote(title.replace(" ", "_"), safe="")
    try:
        summary_resp = _http_get_with_retry(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{encoded}",
            headers={"User-Agent": USER_AGENT},
            timeout=10.0,
        )
    except (urllib.error.URLError, OSError):
        return None
    if summary_resp.status_code != 200:
        return None
    try:
        data = summary_resp.json()
    except ValueError:
        return None
    raw_url = (
        data.get("content_urls", {}).get("desktop", {}).get("page")
        or f"https://en.wikipedia.org/wiki/{encoded}"
    )
    try:
        page_url = validate_external_url(str(raw_url), resolve_dns=False)
    except SecurityValidationError:
        page_url = f"https://en.wikipedia.org/wiki/{encoded}"
    return {
        "title": data.get("title", title),
        "url": page_url,
        "snippet": (data.get("extract") or "")[:1500],
    }


def search_wikipedia(query: str, limit: int = 4, use_cache: bool = True) -> dict[str, Any]:
    """Search Wikipedia articles and fetch structured extracts concurrently."""
    cleaned_query = " ".join(query.strip().split())[:200]
    if not cleaned_query:
        return {"ok": False, "tool": "search_wikipedia", "query": query, "error": "Empty query.", "results": []}

    capped = max(1, min(limit, 6))
    cache_key = f"wiki:{capped}:{cleaned_query.lower()}"
    if use_cache:
        cached = _TOOL_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        search_resp = _http_get_with_retry(
            "https://en.wikipedia.org/w/api.php",
            headers={"User-Agent": USER_AGENT},
            params={
                "action": "query",
                "list": "search",
                "srsearch": cleaned_query,
                "srlimit": capped,
                "format": "json",
                "utf8": 1,
            },
            timeout=10.0,
        )
        if search_resp.status_code != 200:
            return {
                "ok": False,
                "tool": "search_wikipedia",
                "query": cleaned_query,
                "error": f"Wikipedia API returned HTTP {search_resp.status_code}.",
                "results": [],
            }
        search_hits = search_resp.json().get("query", {}).get("search", [])
        titles = [hit.get("title", "") for hit in search_hits if hit.get("title")]
        results: list[dict[str, str]] = []
        if titles:
            with ThreadPoolExecutor(max_workers=min(4, len(titles))) as pool:
                for item in pool.map(_fetch_wikipedia_summary, titles):
                    if item is not None:
                        results.append(item)

        payload = {
            "ok": len(results) > 0,
            "tool": "search_wikipedia",
            "query": cleaned_query,
            "results": results,
            "error": None if results else "No Wikipedia articles matched this query.",
        }
        if use_cache and results:
            _TOOL_CACHE.set(cache_key, payload)
        return payload
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            "ok": False,
            "tool": "search_wikipedia",
            "query": cleaned_query,
            "error": f"Wikipedia lookup failed: {exc}",
            "results": [],
        }


def fetch_webpage(url: str, use_cache: bool = True) -> dict[str, Any]:
    """Safely fetch and extract readable text from a public URL (with IP-pinned SSRF protection)."""
    resolved_ips: list[str] = []
    try:
        current_url = validate_external_url(url, resolve_dns=True, resolved_ips=resolved_ips)
    except SecurityValidationError as exc:
        return {"ok": False, "tool": "fetch_webpage", "url": url, "error": str(exc)}

    cache_key = f"page:{current_url}"
    if use_cache:
        cached = _TOOL_CACHE.get(cache_key)
        if cached is not None:
            return cached

    try:
        response: HttpResponse | None = None
        for _ in range(4):
            pinned = tuple(resolved_ips) if resolved_ips else None
            response = http_request(
                "GET",
                current_url,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain"},
                timeout=10.0,
                max_bytes=MAX_RESPONSE_BYTES,
                follow_redirects=False,
                pinned_ips=pinned,
            )
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "")
                if not location:
                    break
                next_url = urljoin(current_url, location)
                resolved_ips = []
                current_url = validate_external_url(next_url, resolve_dns=True, resolved_ips=resolved_ips)
                continue
            break

        if response is None:
            return {"ok": False, "tool": "fetch_webpage", "url": current_url, "error": "No HTTP response."}

        if response.status_code in {301, 302, 303, 307, 308}:
            return {
                "ok": False,
                "tool": "fetch_webpage",
                "url": current_url,
                "statusCode": response.status_code,
                "error": "Too many redirects while fetching source.",
            }

        if response.status_code >= 400:
            return {
                "ok": False,
                "tool": "fetch_webpage",
                "url": current_url,
                "statusCode": response.status_code,
                "error": f"Source unavailable (HTTP {response.status_code}).",
            }

        content_type = response.headers.get("content-type", "").lower()
        if not any(
            t in content_type
            for t in ("text/", "application/xhtml", "application/json", "application/xml")
        ):
            return {
                "ok": False,
                "tool": "fetch_webpage",
                "url": current_url,
                "statusCode": response.status_code,
                "error": f"Unsupported content type '{content_type}'.",
            }

        raw_text = response.text()
        if "html" in content_type or "<html" in raw_text[:400].lower():
            title, excerpt = extract_html_text(raw_text)
        else:
            title = current_url
            excerpt = " ".join(raw_text.split())[:MAX_EXCERPT_CHARS]

        if len(excerpt.strip()) < 60:
            return {
                "ok": False,
                "tool": "fetch_webpage",
                "url": current_url,
                "statusCode": response.status_code,
                "error": "Page returned insufficient readable text (likely client-rendered or blocked).",
            }

        payload = {
            "ok": True,
            "tool": "fetch_webpage",
            "url": current_url,
            "statusCode": response.status_code,
            "title": title or current_url,
            "excerpt": excerpt,
            "charCount": len(excerpt),
        }
        if use_cache:
            _TOOL_CACHE.set(cache_key, payload)
        return payload
    except SecurityValidationError as exc:
        return {"ok": False, "tool": "fetch_webpage", "url": current_url, "error": str(exc)}
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "tool": "fetch_webpage", "url": current_url, "error": f"Network error: {exc}"}
