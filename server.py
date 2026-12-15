from __future__ import annotations

import hmac
import os
import threading
from dataclasses import asdict
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from inviter.admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from inviter.audit_log import append_audit_logs
from inviter.browser_inviter import CanvaBrowserError, send_invites_via_chrome
from inviter.validators import collect_emails

load_dotenv()

app = Flask(__name__)
_RUN_LOCK = threading.Lock()


def _verify_secret(provided: str) -> tuple[bool, int, str]:
    expected = os.getenv("RENDER_APP_SECRET", "").strip()
    if not expected:
        return False, 503, "RENDER_APP_SECRET is not configured on the server."
    if not provided or not hmac.compare_digest(provided.strip(), expected):
        return False, 401, "Invalid or missing access secret."
    return True, 200, ""


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/invite")
def api_invite():
    payload: dict[str, Any] = request.get_json(silent=True) or {}
    provided_secret = (
        request.headers.get("X-App-Secret")
        or str(payload.get("secret", ""))
    )
    ok, code, err_msg = _verify_secret(provided_secret)
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code

    raw_emails = payload.get("emails")
    if isinstance(raw_emails, str):
        email_items = [line.strip() for line in raw_emails.splitlines() if line.strip()]
    elif isinstance(raw_emails, list):
        email_items = [str(item) for item in raw_emails]
    else:
        return jsonify({"ok": False, "error": "Provide 'emails' as a string or list."}), 400

    try:
        emails = collect_emails(email_items)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if not emails:
        return jsonify({"ok": False, "error": "No valid email addresses provided."}), 400

    mode = str(payload.get("mode", "browser")).strip().lower()
    dry_run = bool(payload.get("dry_run", False))
    cookies_json_text = str(
        payload.get("cookies_json") or os.getenv("CANVA_COOKIES_JSON", "")
    ).strip()

    if not _RUN_LOCK.acquire(timeout=1):
        return jsonify({"ok": False, "error": "Another invite job is currently running."}), 429

    try:
        if mode == "admin-api":
            records = send_invites_via_admin_api(
                emails,
                access_token=os.getenv("CANVA_ACCESS_TOKEN", ""),
                team_id=os.getenv("CANVA_TEAM_ID", ""),
                role=str(payload.get("api_role", "member")),
                dry_run=dry_run,
            )
        else:
            records = send_invites_via_chrome(
                emails,
                profile_dir=os.getenv("CANVA_PROFILE_DIR", "canva_chrome_profile"),
                cookies_file=os.getenv("CANVA_COOKIES_FILE") or None,
                cookies_json_text=cookies_json_text or None,
                headless=False,  # Uses Xvfb virtual display on Render Docker
                wait_login=False,
                require_student_role=not bool(payload.get("skip_role_check", False)),
                dry_run=dry_run,
                logs_dir=os.getenv("CANVA_LOGS_DIR", "logs"),
            )
    except (CanvaBrowserError, CanvaAdminApiError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    finally:
        _RUN_LOCK.release()

    logs_dir = os.getenv("CANVA_LOGS_DIR", "logs")
    append_audit_logs(
        records,
        jsonl_path=f"{logs_dir}/invitations.jsonl",
        csv_path=f"{logs_dir}/invitations.csv",
    )
    return jsonify({"ok": True, "count": len(records), "results": [asdict(r) for r in records]}), 200


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
