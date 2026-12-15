from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import server
from inviter.admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from inviter.audit_log import InviteRecord, append_audit_logs
from inviter.browser_inviter import CanvaBrowserError, load_cookies_json, parse_cookies_json_text
from inviter.cli import main as cli_main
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

        # CLI dry-run smoke test via admin-api with temporary env
        with tempfile.TemporaryDirectory() as tmp:
            import os
            old_tok = os.environ.get("CANVA_ACCESS_TOKEN")
            old_team = os.environ.get("CANVA_TEAM_ID")
            os.environ["CANVA_ACCESS_TOKEN"] = "dummy"
            os.environ["CANVA_TEAM_ID"] = "team_1"
            try:
                rc = cli_main(
                    ["--mode", "admin-api", "--dry-run", "--logs-dir", tmp, "s1@school.edu"]
                )
                self.assertEqual(rc, 0)
                self.assertTrue((Path(tmp) / "invitations.jsonl").exists())
            finally:
                if old_tok is None:
                    os.environ.pop("CANVA_ACCESS_TOKEN", None)
                else:
                    os.environ["CANVA_ACCESS_TOKEN"] = old_tok
                if old_team is None:
                    os.environ.pop("CANVA_TEAM_ID", None)
                else:
                    os.environ["CANVA_TEAM_ID"] = old_team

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
            with self.assertRaises(CanvaBrowserError):
                load_cookies_json(empty_p)

            with self.assertRaises(CanvaBrowserError):
                parse_cookies_json_text("{bad json")

    def test_render_flask_server_endpoints(self) -> None:
        import os

        client = server.app.test_client()
        hz = client.get("/healthz")
        self.assertEqual(hz.status_code, 200)
        self.assertEqual(hz.get_json()["status"], "ok")

        page = client.get("/")
        self.assertEqual(page.status_code, 200)

        old_secret = os.environ.get("RENDER_APP_SECRET")
        try:
            os.environ.pop("RENDER_APP_SECRET", None)
            r_unconf = client.post("/api/invite", json={"emails": "a@school.edu"})
            self.assertEqual(r_unconf.status_code, 503)

            os.environ["RENDER_APP_SECRET"] = "top_secret_123"
            r_bad = client.post(
                "/api/invite",
                headers={"X-App-Secret": "wrong"},
                json={"emails": "a@school.edu"},
            )
            self.assertEqual(r_bad.status_code, 401)

            with tempfile.TemporaryDirectory() as tmp:
                os.environ["CANVA_LOGS_DIR"] = tmp
                with patch("server._submit_browser_task") as mock_submit:
                    mock_submit.return_value = [
                        InviteRecord(
                            email="a@school.edu",
                            mode="browser",
                            role="student",
                            status="dry_run",
                            detail="mocked",
                        )
                    ]
                    r_ok = client.post(
                        "/api/invite",
                        headers={"X-App-Secret": "top_secret_123"},
                        json={
                            "emails": "a@school.edu",
                            "cookies_json": '[{"name":"c","value":"v","domain":".canva.com"}]',
                            "dry_run": True,
                        },
                    )
                    self.assertEqual(r_ok.status_code, 200)
                    body = r_ok.get_json()
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["count"], 1)
                    self.assertTrue(body["chrome_closed_after"])
                    mock_submit.assert_called_once()

                    st = client.get("/api/status", headers={"X-App-Secret": "top_secret_123"})
                    self.assertEqual(st.status_code, 200)
                    self.assertTrue(st.get_json()["ok"])
        finally:
            os.environ.pop("CANVA_LOGS_DIR", None)
            if old_secret is None:
                os.environ.pop("RENDER_APP_SECRET", None)
            else:
                os.environ["RENDER_APP_SECRET"] = old_secret


if __name__ == "__main__":
    unittest.main()
