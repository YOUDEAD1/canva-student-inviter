from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional


@dataclass(slots=True)
class InviteRecord:
    email: str
    mode: str
    role: str
    status: str  # "sent" | "dry_run" | "failed"
    detail: str = ""
    invitation_url: str = ""
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if not self.timestamp_utc:
            self.timestamp_utc = datetime.now(timezone.utc).isoformat()


def append_audit_logs(
    records: Iterable[InviteRecord],
    *,
    jsonl_path: str | Path = "logs/invitations.jsonl",
    csv_path: Optional[str | Path] = "logs/invitations.csv",
) -> None:
    items = list(records)
    if not items:
        return

    jp = Path(jsonl_path)
    jp.parent.mkdir(parents=True, exist_ok=True)
    with jp.open("a", encoding="utf-8") as f:
        for rec in items:
            f.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")

    if csv_path is not None:
        cp = Path(csv_path)
        cp.parent.mkdir(parents=True, exist_ok=True)
        write_header = not cp.exists()
        fieldnames = [
            "timestamp_utc",
            "email",
            "mode",
            "role",
            "status",
            "detail",
            "invitation_url",
        ]
        with cp.open("a", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if write_header:
                writer.writeheader()
            for rec in items:
                writer.writerow(asdict(rec))
