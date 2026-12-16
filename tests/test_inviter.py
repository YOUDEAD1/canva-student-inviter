from __future__ import annotations

import csv
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import server
import worker
from inviter.admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from inviter.audit_log import InviteRecord, append_audit_logs
from inviter.browser_inviter import (
    load_cookies_json,
    parse_canva_invite_create_response,
    parse_cookies_json_text,
)
from inviter.cookies_utils import CookieFormatError
from inviter.job_queue import JobQueueStore
from inviter.validators import chunk_list, collect_emails, validate_email


class TestCanvaStudentInviter(unittest.TestCase):
    def test_validate_and_collect_emails(self) -> None:
        self.assertEqual(validate_email("  Student.One@School.EDU, "), "student.one@school.edu")
        with self.assertRaises(ValueError):
            validate_email("not-an-email")

        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "students.txt"
            txt.write_text("# comment\ns1@school.edu\nS2@School.edu; s1@school.edu\n", encoding="utf-8")
            collected = collect_emails(
                ["s3@school.edu, s2@school.edu", "s4@school.edu"],
                file_path=txt,
            )
            self.assertEqual(
                collected,
                ["s3@school.edu", "s2@school.edu", "s4@school.edu", "s1@school.edu"],
            )

        self.assertEqual(chunk_list(["a", "b", "c", "d", "e"], 2), [["a", "b"], ["c", "d"], ["e"]])

    def test_audit_log_writes_jsonl_and_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jp = Path(tmp) / "inv.jsonl"
            cp = Path(tmp) / "inv.csv"
            recs = [
                InviteRecord(
                    email="a@school.edu",
                    mode="browser",
                    role="student",
                    status="dry_run",
                    detail="preview",
                )
            ]
            append_audit_logs(recs, jsonl_path=jp, csv_path=cp)
            lines = jp.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["email"], "a@school.edu")
            with cp.open("r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "dry_run")

    def test_admin_api_inviter_mocked_and_dry_run(self) -> None:
        with self.assertRaises(CanvaAdminApiError):
            send_invites_via_admin_api(["a@school.edu"], access_token="", team_id="t1")

        fake_session = MagicMock()
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.content = b'{"invitation_url":"https://www.canva.com/invite/xyz"}'
        fake_resp.json.return_value = {"invitation_url": "https://www.canva.com/invite/xyz"}
        fake_session.post.return_value = fake_resp

        sent = send_invites_via_admin_api(
            ["a@school.edu"],
            access_token="tok123",
            team_id="team_42",
            role="member",
            delay_seconds=0,
            session=fake_session,
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].status, "sent")
        self.assertEqual(sent[0].invitation_url, "https://www.canva.com/invite/xyz")
        fake_session.post.assert_called_once()

    def test_load_cookies_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cookies.json"
            p.write_text(
                json.dumps(
                    [
                        {
                            "name": "canva_sid",
                            "value": "abc123",
                            "domain": ".canva.com",
                            "path": "/",
                            "secure": True,
                            "httpOnly": True,
                            "sameSite": "no_restriction",
                            "expirationDate": 1893456000,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            loaded = load_cookies_json(p)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["sameSite"], "None")
            self.assertEqual(loaded[0]["name"], "canva_sid")

            empty_p = Path(tmp) / "empty.json"
            empty_p.write_text("[]", encoding="utf-8")
            with self.assertRaises(CookieFormatError):
                load_cookies_json(empty_p)

            with self.assertRaises(CookieFormatError):
                parse_cookies_json_text("{bad json")

    def test_parse_canva_invite_create_response(self) -> None:
        raw = json.dumps(
            {
                "A?": "A",
                "A": [
                    {
                        "A": "Student.One@Gmail.com",
                        "B": "B",
                        "M": "https://www.canva.com/brand/join?token=abc123",
                    }
                ],
            }
        )
        parsed = parse_canva_invite_create_response(raw)
        self.assertEqual(parsed, {"student.one@gmail.com": "https://www.canva.com/brand/join?token=abc123"})
        self.assertEqual(parse_canva_invite_create_response("not json"), {})
        self.assertEqual(parse_canva_invite_create_response('{"A": []}'), {})

    def test_render_queue_and_worker_flow(self) -> None:
        client = server.app.test_client()
        hz = client.get("/healthz")
        self.assertEqual(hz.status_code, 200)
        self.assertEqual(hz.get_json()["status"], "ok")

        page = client.get("/")
        self.assertEqual(page.status_code, 200)

        old_secret = os.environ.get("RENDER_APP_SECRET")
        old_db = os.environ.get("QUEUE_DB_PATH")
        try:
            os.environ.pop("RENDER_APP_SECRET", None)
            r_unconf = client.post("/api/invite", json={"emails": "a@school.edu"})
            self.assertEqual(r_unconf.status_code, 503)

            with tempfile.TemporaryDirectory() as tmp:
                db_path = str(Path(tmp) / "queue.db")
                os.environ["QUEUE_DB_PATH"] = db_path
                os.environ["RENDER_APP_SECRET"] = "top_secret_123"

                r_bad = client.post(
                    "/api/invite",
                    headers={"X-App-Secret": "wrong"},
                    json={"emails": "a@school.edu"},
                )
                self.assertEqual(r_bad.status_code, 401)

                # Update cookies via /api/cookies
                ck_res = client.post(
                    "/api/cookies",
                    headers={"X-App-Secret": "top_secret_123"},
                    json={"cookies_json": '[{"name":"c","value":"v","domain":".canva.com"}]'},
                )
                self.assertEqual(ck_res.status_code, 200)
                self.assertEqual(ck_res.get_json()["cookie_count"], 1)

                # Enqueue invite job
                q_res = client.post(
                    "/api/invite",
                    headers={"X-App-Secret": "top_secret_123"},
                    json={"emails": "a@school.edu", "dry_run": True},
                )
                self.assertEqual(q_res.status_code, 202)
                job_id = q_res.get_json()["job"]["id"]

                # Worker claims job
                nxt = client.get("/api/jobs/next?worker=test-pc", headers={"X-App-Secret": "top_secret_123"})
                self.assertEqual(nxt.status_code, 200)
                claimed = nxt.get_json()["job"]
                self.assertEqual(claimed["id"], job_id)
                self.assertIn("canva.com", claimed["cookies_json"])

                # Worker completes job
                done = client.post(
                    f"/api/jobs/{job_id}/complete",
                    headers={"X-App-Secret": "top_secret_123"},
                    json={
                        "status": "completed",
                        "results": [{"email": "a@school.edu", "status": "dry_run", "role": "student"}],
                    },
                )
                self.assertEqual(done.status_code, 200)
                self.assertEqual(done.get_json()["job"]["status"], "completed")

                # Worker module process_one_job integration test with mocked Chrome
                q2 = client.post(
                    "/api/invite",
                    headers={"X-App-Secret": "top_secret_123"},
                    json={"emails": "b@school.edu", "dry_run": True},
                )
                self.assertEqual(q2.status_code, 202)

                fake_http = MagicMock()
                fake_http.get.side_effect = lambda url, **kw: type(
                    "R",
                    (),
                    {
                        "raise_for_status": lambda s: None,
                        "json": lambda s: client.get(
                            "/api/jobs/next?worker=mock-pc", headers={"X-App-Secret": "top_secret_123"}
                        ).get_json(),
                    },
                )()

                def _fake_post(url, **kw):
                    suffix = url.split("https://mock.render")[-1]
                    resp = client.post(suffix, headers={"X-App-Secret": "top_secret_123"}, json=kw.get("json"))
                    return type(
                        "R",
                        (),
                        {"raise_for_status": lambda s: None, "json": lambda s: resp.get_json()},
                    )()

                fake_http.post.side_effect = _fake_post

                with patch("worker.send_invites_via_chrome") as mock_chrome:
                    mock_chrome.return_value = [
                        InviteRecord(
                            email="b@school.edu",
                            mode="browser",
                            role="student",
                            status="dry_run",
                            detail="ok",
                        )
                    ]
                    did = worker.process_one_job(
                        render_url="https://mock.render",
                        app_secret="top_secret_123",
                        worker_name="mock-pc",
                        profile_dir=Path(tmp) / "prof",
                        local_cookies_file=None,
                        background_window=True,
                        logs_dir=Path(tmp) / "logs",
                        logger=logging.getLogger("test_worker"),
                        session=fake_http,
                    )
                    self.assertTrue(did)
                    mock_chrome.assert_called_once()

                jobs_list = client.get("/api/jobs", headers={"X-App-Secret": "top_secret_123"}).get_json()
                self.assertTrue(jobs_list["worker_online"])
                self.assertEqual(jobs_list["jobs"][0]["status"], "completed")

                store = server._STORE_CACHE.pop(db_path, None)
                if store is not None:
                    store.close()
        finally:
            if old_secret is None:
                os.environ.pop("RENDER_APP_SECRET", None)
            else:
                os.environ["RENDER_APP_SECRET"] = old_secret
            if old_db is None:
                os.environ.pop("QUEUE_DB_PATH", None)
            else:
                os.environ["QUEUE_DB_PATH"] = old_db


if __name__ == "__main__":
    unittest.main()
