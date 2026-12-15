from __future__ import annotations

import hmac
import os
import queue
import threading
from concurrent.futures import Future
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Callable, Optional, TypeVar

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

from inviter.admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from inviter.audit_log import append_audit_logs
from inviter.browser_inviter import CanvaBrowserError, WarmCanvaSession
from inviter.validators import collect_emails

load_dotenv()

app = Flask(__name__)

T = TypeVar("T")

_TASK_QUEUE: queue.Queue[tuple[Callable[[WarmCanvaSession], Any], Future]] = queue.Queue()
_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_SESSION_STATE: dict[str, Any] = {
    "chrome_open": False,
    "warmed": False,
    "warming": False,
    "last_warm_at_utc": None,
    "last_error": None,
}


def _create_session() -> WarmCanvaSession:
    return WarmCanvaSession(
        profile_dir=os.getenv("CANVA_PROFILE_DIR", "canva_chrome_profile"),
        cookies_file=os.getenv("CANVA_COOKIES_FILE") or None,
        cookies_json_text=os.getenv("CANVA_COOKIES_JSON") or None,
        headless=False,  # Uses Xvfb virtual display on Render Docker
        logs_dir=os.getenv("CANVA_LOGS_DIR", "logs"),
    )


def _playwright_worker_loop() -> None:
    """Dedicated single OS thread owning Playwright greenlets and the warm Chrome instance."""
    session = _create_session()
    while True:
        fn, fut = _TASK_QUEUE.get()
        try:
            result = fn(session)
            with _STATE_LOCK:
                _SESSION_STATE["chrome_open"] = session.is_open
                _SESSION_STATE["warmed"] = session.warmed
                _SESSION_STATE["last_error"] = None
            fut.set_result(result)
        except Exception as exc:
            with _STATE_LOCK:
                _SESSION_STATE["chrome_open"] = session.is_open
                _SESSION_STATE["warmed"] = session.warmed
                _SESSION_STATE["last_error"] = str(exc)
            fut.set_exception(exc)
        finally:
            _TASK_QUEUE.task_done()


def _ensure_worker_started() -> None:
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        t = threading.Thread(target=_playwright_worker_loop, name="pw-warm-worker", daemon=True)
        t.start()
        _WORKER_STARTED = True


def _submit_browser_task(fn: Callable[[WarmCanvaSession], T]) -> T:
    _ensure_worker_started()
    fut: Future = Future()
    _TASK_QUEUE.put((fn, fut))
    return fut.result()


def _trigger_background_warm() -> None:
    def _warm_job() -> None:
        with _STATE_LOCK:
            _SESSION_STATE["warming"] = True
        try:
            def _do(sess: WarmCanvaSession) -> bool:
                sess.warm_up(cookies_json_text=os.getenv("CANVA_COOKIES_JSON") or None)
                return True

            _submit_browser_task(_do)
            with _STATE_LOCK:
                _SESSION_STATE["last_warm_at_utc"] = datetime.now(timezone.utc).isoformat()
        except Exception:
            # Error already captured in _SESSION_STATE["last_error"]
            pass
        finally:
            with _STATE_LOCK:
                _SESSION_STATE["warming"] = False

    threading.Thread(target=_warm_job, name="pw-boot-warm", daemon=True).start()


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


@app.get("/api/status")
def api_status():
    provided_secret = request.headers.get("X-App-Secret") or request.args.get("secret", "")
    ok, code, err_msg = _verify_secret(provided_secret)
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code
    with _STATE_LOCK:
        snap = dict(_SESSION_STATE)
    return jsonify({"ok": True, **snap}), 200


@app.post("/api/warm")
def api_warm():
    payload: dict[str, Any] = request.get_json(silent=True) or {}
    provided_secret = request.headers.get("X-App-Secret") or str(payload.get("secret", ""))
    ok, code, err_msg = _verify_secret(provided_secret)
    if not ok:
        return jsonify({"ok": False, "error": err_msg}), code

    cookies_json_text = str(
        payload.get("cookies_json") or os.getenv("CANVA_COOKIES_JSON", "")
    ).strip()

    with _STATE_LOCK:
        _SESSION_STATE["warming"] = True
    try:
        def _do(sess: WarmCanvaSession) -> dict[str, Any]:
            sess.warm_up(cookies_json_text=cookies_json_text or None)
            return {"chrome_open": sess.is_open, "warmed": sess.warmed}

        res = _submit_browser_task(_do)
        with _STATE_LOCK:
            _SESSION_STATE["last_warm_at_utc"] = datetime.now(timezone.utc).isoformat()
        return jsonify({"ok": True, **res}), 200
    except CanvaBrowserError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    finally:
        with _STATE_LOCK:
            _SESSION_STATE["warming"] = False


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
    keep_warm = bool(payload.get("keep_warm", False))
    close_after = not keep_warm
    cookies_json_text = str(
        payload.get("cookies_json") or os.getenv("CANVA_COOKIES_JSON", "")
    ).strip()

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
            def _do_invite(sess: WarmCanvaSession):
                return sess.send_invites(
                    emails,
                    cookies_json_text=cookies_json_text or None,
                    dry_run=dry_run,
                    require_student_role=not bool(payload.get("skip_role_check", False)),
                    close_after=close_after,
                )

            records = _submit_browser_task(_do_invite)
    except (CanvaBrowserError, CanvaAdminApiError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502

    logs_dir = os.getenv("CANVA_LOGS_DIR", "logs")
    append_audit_logs(
        records,
        jsonl_path=f"{logs_dir}/invitations.jsonl",
        csv_path=f"{logs_dir}/invitations.csv",
    )
    return jsonify(
        {
            "ok": True,
            "count": len(records),
            "chrome_closed_after": close_after if mode != "admin-api" else True,
            "results": [asdict(r) for r in records],
        }
    ), 200


if os.getenv("CANVA_WARM_ON_BOOT", "0").strip() == "1":
    _trigger_background_warm()


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
