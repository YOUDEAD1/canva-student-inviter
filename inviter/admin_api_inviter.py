from __future__ import annotations

import time
from typing import Optional

import requests

from .audit_log import InviteRecord
from .config import CANVA_ADMIN_INVITE_URL_TEMPLATE


class CanvaAdminApiError(RuntimeError):
    """Raised when Canva Admin API configuration or request fails."""


def send_invites_via_admin_api(
    emails: list[str],
    *,
    access_token: str,
    team_id: str,
    role: str = "member",
    delay_seconds: float = 0.5,
    dry_run: bool = False,
    session: Optional[requests.Session] = None,
) -> list[InviteRecord]:
    """Invite users via documented Canva Admin API (Enterprise/Districts/Campus plans).

    Endpoint: POST https://api.canva.com/admin/v1/teams/{teamId}/invitations
    """
    clean_token = access_token.strip()
    clean_team = team_id.strip()
    if not clean_token or not clean_team:
        raise CanvaAdminApiError(
            "CANVA_ACCESS_TOKEN and CANVA_TEAM_ID are required for admin-api mode."
        )

    url = CANVA_ADMIN_INVITE_URL_TEMPLATE.format(team_id=clean_team)
    http = session or requests.Session()
    headers = {
        "Authorization": f"Bearer {clean_token}",
        "Content-Type": "application/json",
    }

    results: list[InviteRecord] = []
    for idx, email in enumerate(emails):
        if dry_run:
            results.append(
                InviteRecord(
                    email=email,
                    mode="admin-api",
                    role=role,
                    status="dry_run",
                    detail=f"Would POST {url}",
                )
            )
            continue

        try:
            resp = http.post(
                url,
                headers=headers,
                json={"email": email, "role": role},
                timeout=20,
            )
            if 200 <= resp.status_code < 300:
                data = resp.json() if resp.content else {}
                inv_url = str(
                    data.get("invitation_url")
                    or (data.get("invitation") or {}).get("invitation_url")
                    or ""
                )
                results.append(
                    InviteRecord(
                        email=email,
                        mode="admin-api",
                        role=role,
                        status="sent",
                        detail=f"HTTP {resp.status_code}",
                        invitation_url=inv_url,
                    )
                )
            else:
                body_snippet = resp.text[:300].strip()
                results.append(
                    InviteRecord(
                        email=email,
                        mode="admin-api",
                        role=role,
                        status="failed",
                        detail=f"HTTP {resp.status_code}: {body_snippet}",
                    )
                )
        except requests.RequestException as exc:
            results.append(
                InviteRecord(
                    email=email,
                    mode="admin-api",
                    role=role,
                    status="failed",
                    detail=str(exc),
                )
            )

        if idx < len(emails) - 1 and delay_seconds > 0:
            time.sleep(delay_seconds)

    return results
