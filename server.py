from __future__ import annotations

import hmac
import os
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from inviter.admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from inviter.cookies_utils import CookieFormatError, parse_cookies_json_text
from inviter.job_queue import JobQueueStore
from inviter.validators import collect_emails

load_dotenv()

app = Flask(__name__)

_STORE_CACHE: dict[str, JobQueueStore] = {}


def get_store() -> JobQueueStore:
    db_path = os.getenv("QUEUE_DB_PATH", "queue.db")
    store = _STORE_CACHE.get(db_path)
    if store is None:
        store = JobQueueStore(db_path)
        _STORE_CACHE[db_path] = store
    return store


def _verify_secret(provided: str) -> tuple[bool, int, str]:
    expected = os.getenv("RENDER_APP_SECRET", "").strip()
    if not expected:
        return False, 503, "RENDER_APP_SECRET is not configured on the server."
    if not provided or not hmac.compare_digest(provided.strip(), expected):
        return False, 401, "Invalid or missing access secret."
    return True, 200, ""


def _provided_secret(payload: Optional[dict[str, Any]] = None) -> str:
    return (
        request.headers.get("X-App-Secret")
        or request.args.get("secret", "")
        or (str(payload.get("secret", "")) if payload else "")
    )


def _worker_status_snapshot(store: JobQueueStore) -> dict[str, Any]:
    hb = store.get_setting("worker_last_seen")
    cookies_row = store.get_setting("cookies_json")
    env_cookies = bool(os.getenv("CANVA_COOKIES_JSON", "").strip())

    online = False
    worker_name = None
    last_seen_utc = None
    if hb is not None:
        worker_name, last_seen_utc = hb
        try:
            dt = datetime.fromisoformat(last_seen_utc)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt).total_seconds()
            online = age <= 45
        except Exception:
            online = False

    return {
        "worker_online": online,
        "worker_name": worker_name,
        "worker_last_seen_utc": last_seen_utc,
        "has_saved_cookies": bool(cookies_row is not None or env_cookies),
        "cookies_updated_at_utc": cookies_row[1] if cookies_row else None,
    }


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/status")
def api_status():
    ok, code, err_msg = _verify_secret(_provided_secret())
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code
    store = get_store()
    return jsonify({"ok": True, **_worker_status_snapshot(store)}), 200


@app.post("/api/cookies")
def api_cookies():
    payload: dict[str, Any] = request.get_json(silent=True) or {}
    ok, code, err_msg = _verify_secret(_provided_secret(payload))
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code

    raw_cookies = str(payload.get("cookies_json") or "").strip()
    if not raw_cookies:
        return jsonify({"ok": False, "error": "Provide non-empty cookies_json."}), 400
    try:
        parsed = parse_cookies_json_text(raw_cookies, source_label="cookies_json")
    except CookieFormatError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    store = get_store()
    updated_at = store.set_setting("cookies_json", raw_cookies)
    return jsonify(
        {
            "ok": True,
            "cookie_count": len(parsed),
            "cookies_updated_at_utc": updated_at,
        }
    ), 200


@app.get("/api/jobs")
def api_jobs():
    ok, code, err_msg = _verify_secret(_provided_secret())
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code
    store = get_store()
    return jsonify(
        {
            "ok": True,
            **_worker_status_snapshot(store),
            "jobs": store.list_jobs(limit=25),
        }
    ), 200


@app.get("/api/jobs/next")
def api_jobs_next():
    ok, code, err_msg = _verify_secret(_provided_secret())
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code

    worker_name = (request.args.get("worker") or "windows-pc").strip()[:64]
    store = get_store()
    job = store.claim_next_job(worker_name=worker_name)
    if job is None:
        return jsonify({"ok": True, "job": None}), 200

    if not job.get("cookies_json"):
        stored = store.get_setting("cookies_json")
        if stored is not None:
            job["cookies_json"] = stored[0]
        elif os.getenv("CANVA_COOKIES_JSON", "").strip():
            job["cookies_json"] = os.getenv("CANVA_COOKIES_JSON", "").strip()

    return jsonify({"ok": True, "job": job}), 200


@app.post("/api/jobs/<job_id>/complete")
def api_job_complete(job_id: str):
    payload: dict[str, Any] = request.get_json(silent=True) or {}
    ok, code, err_msg = _verify_secret(_provided_secret(payload))
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code

    status = str(payload.get("status", "")).strip().lower()
    if status not in ("completed", "failed"):
        return jsonify({"ok": False, "error": "status must be 'completed' or 'failed'."}), 400

    store = get_store()
    updated = store.complete_job(
        job_id,
        status=status,
        results=payload.get("results"),
        error=payload.get("error"),
    )
    if updated is None:
        return jsonify({"ok": False, "error": f"Job not found: {job_id}"}), 404
    return jsonify({"ok": True, "job": updated}), 200


@app.post("/api/invite")
def api_invite():
    payload: dict[str, Any] = request.get_json(silent=True) or {}
    ok, code, err_msg = _verify_secret(_provided_secret(payload))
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

    mode = str(payload.get("mode", "queue")).strip().lower()
    dry_run = bool(payload.get("dry_run", False))
    skip_role_check = bool(payload.get("skip_role_check", False))
    cookies_json_text = str(payload.get("cookies_json") or "").strip()

    if cookies_json_text:
        try:
            parse_cookies_json_text(cookies_json_text, source_label="cookies_json")
        except CookieFormatError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    if mode == "admin-api":
        try:
            records = send_invites_via_admin_api(
                emails,
                access_token=os.getenv("CANVA_ACCESS_TOKEN", ""),
                team_id=os.getenv("CANVA_TEAM_ID", ""),
                role=str(payload.get("api_role", "member")),
                dry_run=dry_run,
            )
            return jsonify({"ok": True, "count": len(records), "results": [asdict(r) for r in records]}), 200
        except CanvaAdminApiError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

    store = get_store()
    if cookies_json_text:
        store.set_setting("cookies_json", cookies_json_text)

    job = store.enqueue_job(
        emails,
        dry_run=dry_run,
        skip_role_check=skip_role_check,
        cookies_json=cookies_json_text or None,
    )
    snap = _worker_status_snapshot(store)
    return jsonify(
        {
            "ok": True,
            "queued": True,
            "job": job,
            **snap,
        }
    ), 202


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
