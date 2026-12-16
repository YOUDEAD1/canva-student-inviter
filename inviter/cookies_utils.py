from __future__ import annotations

import json
from pathlib import Path


class CookieFormatError(ValueError):
    """Raised when exported browser cookies JSON is invalid or empty."""


def parse_cookies_json_text(raw_text: str, source_label: str = "cookies JSON") -> list[dict]:
    """Parse and normalize exported browser cookies JSON text safely."""
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CookieFormatError(f"Invalid JSON in {source_label}: {exc}") from exc

    if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
        items = raw["cookies"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise CookieFormatError("Cookies JSON must be a list of cookie objects or {'cookies': [...]}.")

    normalized: list[dict] = []
    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
    }
    for c in items:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name", "")).strip()
        value = str(c.get("value", ""))
        domain = str(c.get("domain", "")).strip()
        if not name or not domain:
            continue
        entry: dict = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", False)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        exp = c.get("expirationDate", c.get("expires"))
        if isinstance(exp, (int, float)) and exp > 0:
            entry["expires"] = float(exp)
        ss = str(c.get("sameSite") or "").strip().lower()
        if ss in same_site_map:
            entry["sameSite"] = same_site_map[ss]
        normalized.append(entry)

    if not normalized:
        raise CookieFormatError(f"No valid cookie entries found in {source_label}.")
    return normalized


def load_cookies_json(cookies_file: str | Path) -> list[dict]:
    """Load exported browser cookies JSON file (e.g. Cookie-Editor / Playwright format)."""
    path = Path(cookies_file)
    if not path.exists():
        raise CookieFormatError(f"Cookies file not found: {path}")
    return parse_cookies_json_text(path.read_text(encoding="utf-8"), source_label=str(path))
