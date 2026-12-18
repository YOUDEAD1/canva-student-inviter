"""Lightweight, zero-key live web search aggregator for real-time 2026/2027+ awareness."""
from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

import httpx

_SEARCH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL_SECONDS = 900.0
_MAX_CACHE_ENTRIES = 64
_USER_AGENT = "LaraSupportBot/2.0 (+https://larastock.store)"


def strip_html_tags(raw: str, limit: int = 240) -> str:
    txt = html.unescape(str(raw or ""))
    txt = re.sub(r"<[^>]+>", " ", txt)
    return " ".join(txt.split())[:limit]


def _has_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


def _is_safe_public_url(url: str) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        return False, "يُسمح فقط بروابط http/https العامة."
    host = (parsed.hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return False, "رابط محلي غير مسموح بفحصه."
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False, "عنوان شبكة خاص غير مسموح بفحصه."
    except ValueError:
        if host.endswith(".local") or host.endswith(".internal"):
            return False, "نطاق داخلي غير مسموح بفحصه."
    return True, host


def _parse_gnews_rss(xml_text: str, limit: int = 5) -> list[dict[str, str]]:
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[dict[str, str]] = []
    for item in root.findall("./channel/item")[:limit]:
        title = strip_html_tags(item.findtext("title") or "", limit=180)
        pub_date = strip_html_tags(item.findtext("pubDate") or "", limit=48)
        link = (item.findtext("link") or "").strip()
        desc = strip_html_tags(item.findtext("description") or "", limit=220)
        if title:
            out.append(
                {
                    "source": "google_news",
                    "date": pub_date,
                    "title": title,
                    "snippet": desc or title,
                    "url": link,
                }
            )
    return out


def _parse_hn_json(payload: Any, limit: int = 4) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, str]] = []
    for hit in (payload.get("hits") or [])[:limit]:
        if not isinstance(hit, dict):
            continue
        title = strip_html_tags(str(hit.get("title") or ""), limit=180)
        created = str(hit.get("created_at") or "")[:10]
        url = str(hit.get("url") or "").strip()
        if not url and hit.get("objectID"):
            url = f"https://news.ycombinator.com/item?id={hit['objectID']}"
        if title:
            out.append(
                {
                    "source": "hacker_news",
                    "date": created,
                    "title": title,
                    "snippet": f"{title} ({created})" if created else title,
                    "url": url,
                }
            )
    return out


def _parse_wiki_json(payload: Any, lang: str = "en", limit: int = 3) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    hits = ((payload.get("query") or {}).get("search")) or []
    out: list[dict[str, str]] = []
    for h in hits[:limit]:
        if not isinstance(h, dict):
            continue
        title = strip_html_tags(str(h.get("title") or ""), limit=140)
        snippet = strip_html_tags(str(h.get("snippet") or ""), limit=240)
        ts = str(h.get("timestamp") or "")[:10]
        if title:
            out.append(
                {
                    "source": f"wikipedia_{lang}",
                    "date": ts,
                    "title": title,
                    "snippet": snippet,
                    "url": f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
                }
            )
    return out


def _parse_ddg_json(payload: Any) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    out: list[dict[str, str]] = []
    abstract = strip_html_tags(str(payload.get("AbstractText") or payload.get("Answer") or ""), limit=280)
    if abstract:
        out.append(
            {
                "source": str(payload.get("AbstractSource") or "instant_answer"),
                "date": "",
                "title": strip_html_tags(str(payload.get("Heading") or abstract[:80]), limit=140),
                "snippet": abstract,
                "url": str(payload.get("AbstractURL") or "").strip(),
            }
        )
    return out


def _build_source_specs(query: str) -> list[tuple[str, str, dict[str, Any]]]:
    specs: list[tuple[str, str, dict[str, Any]]] = [
        (
            "gnews_en",
            "https://news.google.com/rss/search",
            {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"},
        ),
        (
            "hn",
            "https://hn.algolia.com/api/v1/search",
            {"query": query, "tags": "story", "hitsPerPage": 4},
        ),
        (
            "wiki_en",
            "https://en.wikipedia.org/w/api.php",
            {"action": "query", "list": "search", "srsearch": query, "srlimit": 3, "format": "json"},
        ),
        (
            "ddg",
            "https://api.duckduckgo.com/",
            {"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
        ),
    ]
    if _has_arabic(query):
        specs.insert(
            1,
            (
                "gnews_ar",
                "https://news.google.com/rss/search",
                {"q": query, "hl": "ar", "gl": "EG", "ceid": "AR:ar"},
            ),
        )
        specs.insert(
            3,
            (
                "wiki_ar",
                "https://ar.wikipedia.org/w/api.php",
                {"action": "query", "list": "search", "srsearch": query, "srlimit": 3, "format": "json"},
            ),
        )
    return specs


def _decode_source_results(tag: str, text: str) -> list[dict[str, str]]:
    if tag in {"gnews_en", "gnews_ar"}:
        return _parse_gnews_rss(text, limit=5 if tag == "gnews_en" else 4)
    try:
        data = json.loads(text)
    except Exception:
        return []
    if tag == "hn":
        return _parse_hn_json(data, limit=4)
    if tag == "wiki_en":
        return _parse_wiki_json(data, lang="en", limit=3)
    if tag == "wiki_ar":
        return _parse_wiki_json(data, lang="ar", limit=3)
    if tag == "ddg":
        return _parse_ddg_json(data)
    return []


def _assemble_search_payload(query: str, chunks: list[tuple[str, str]], max_results: int) -> dict[str, Any]:
    seen_titles: set[str] = set()
    merged: list[dict[str, str]] = []
    for tag, body in chunks:
        for item in _decode_source_results(tag, body):
            key = re.sub(r"\W+", "", item.get("title", "").lower())[:60]
            if not key or key in seen_titles:
                continue
            seen_titles.add(key)
            merged.append(item)
            if len(merged) >= max_results:
                break
        if len(merged) >= max_results:
            break
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return {
        "ok": True,
        "query": query,
        "searched_at_utc": now_iso,
        "count": len(merged),
        "results": merged,
    }


def _cache_get(norm_q: str) -> dict[str, Any] | None:
    hit = _SEARCH_CACHE.get(norm_q)
    if not hit:
        return None
    ts, payload = hit
    if (time.monotonic() - ts) > _CACHE_TTL_SECONDS:
        _SEARCH_CACHE.pop(norm_q, None)
        return None
    return payload


def _cache_put(norm_q: str, payload: dict[str, Any]) -> None:
    if len(_SEARCH_CACHE) >= _MAX_CACHE_ENTRIES:
        oldest = min(_SEARCH_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _SEARCH_CACHE.pop(oldest, None)
    _SEARCH_CACHE[norm_q] = (time.monotonic(), payload)


async def async_web_search(
    query: str,
    http_client: httpx.AsyncClient | None = None,
    max_results: int = 8,
) -> dict[str, Any]:
    """Perform live free web search concurrently across Google News RSS, HN, Wikipedia, and DDG."""
    cleaned = " ".join((query or "").split())[:200]
    if not cleaned:
        return {"ok": False, "error": "استعلام البحث فارغ.", "results": []}
    norm_q = cleaned.lower()
    cached = _cache_get(norm_q)
    if cached is not None:
        return cached

    specs = _build_source_specs(cleaned)
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=8.0)

    async def _fetch_one(tag: str, url: str, params: dict[str, Any]) -> tuple[str, str]:
        try:
            resp = await client.get(
                url,
                params=params,
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=True,
                timeout=7.5,
            )
            if resp.status_code == 200:
                return tag, resp.text
        except Exception:
            pass
        return tag, ""

    try:
        chunks = await asyncio.gather(*[_fetch_one(t, u, p) for t, u, p in specs])
    finally:
        if own_client:
            await client.aclose()

    payload = _assemble_search_payload(cleaned, list(chunks), max_results=max(1, min(12, max_results)))
    if payload.get("results"):
        _cache_put(norm_q, payload)
    return payload


def live_web_search(query: str, max_results: int = 8) -> dict[str, Any]:
    """Synchronous live web search helper using stdlib urllib."""
    cleaned = " ".join((query or "").split())[:200]
    if not cleaned:
        return {"ok": False, "error": "استعلام البحث فارغ.", "results": []}
    norm_q = cleaned.lower()
    cached = _cache_get(norm_q)
    if cached is not None:
        return cached

    chunks: list[tuple[str, str]] = []
    for tag, url, params in _build_source_specs(cleaned):
        full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        req = urllib.request.Request(full_url, headers={"User-Agent": _USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=6) as resp:
                if getattr(resp, "status", 200) == 200:
                    chunks.append((tag, resp.read().decode("utf-8", errors="replace")))
        except Exception:
            chunks.append((tag, ""))

    payload = _assemble_search_payload(cleaned, chunks, max_results=max(1, min(12, max_results)))
    if payload.get("results"):
        _cache_put(norm_q, payload)
    return payload


def fetch_public_url(url: str, max_chars: int = 2000) -> dict[str, Any]:
    """Fetch a public http(s) page safely and return title + text summary."""
    ok, host_or_err = _is_safe_public_url(url)
    if not ok:
        return {"ok": False, "safe_to_fetch": False, "error": host_or_err}
    req = urllib.request.Request(url.strip(), headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            ctype = str(resp.headers.get("Content-Type", "")).lower()
            raw = resp.read(32_000).decode("utf-8", errors="replace")
            title_m = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.IGNORECASE | re.DOTALL)
            title = strip_html_tags(title_m.group(1), limit=160) if title_m else ""
            if "html" in ctype or "<html" in raw[:300].lower():
                no_script = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
                preview = strip_html_tags(no_script, limit=max_chars)
            else:
                preview = raw[:max_chars]
            return {
                "ok": True,
                "safe_to_fetch": True,
                "status_code": getattr(resp, "status", 200),
                "final_url": resp.geturl(),
                "host": host_or_err,
                "title": title,
                "content_preview": preview,
            }
    except Exception as exc:
        return {"ok": False, "safe_to_fetch": True, "host": host_or_err, "error": f"تعذر فتح الرابط: {exc}"}
