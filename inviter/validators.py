from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")


def validate_email(raw: str) -> str:
    """Normalize and validate an email address."""
    cleaned = raw.strip().strip(",;").lower()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.match(cleaned):
        raise ValueError(f"Invalid email address: {raw!r}")
    return cleaned


def collect_emails(
    cli_items: Iterable[str],
    *,
    file_path: Optional[str | Path] = None,
) -> list[str]:
    """Parse emails from CLI positional arguments (space or comma separated) and an optional file.

    Returns deduplicated emails preserving first-seen order.
    """
    raw_candidates: list[str] = []

    for item in cli_items:
        for part in item.replace(";", ",").split(","):
            stripped = part.strip()
            if stripped:
                raw_candidates.append(stripped)

    if file_path is not None:
        p = Path(file_path)
        if not p.exists():
            raise FileNotFoundError(f"Emails file not found: {p}")
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for part in line.replace(";", ",").split(","):
                stripped = part.strip()
                if stripped:
                    raw_candidates.append(stripped)

    seen: set[str] = set()
    unique: list[str] = []
    for candidate in raw_candidates:
        valid = validate_email(candidate)
        if valid not in seen:
            seen.add(valid)
            unique.append(valid)
    return unique


def chunk_list(items: list[str], batch_size: int) -> list[list[str]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]
