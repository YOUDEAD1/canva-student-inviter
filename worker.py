from __future__ import annotations

import argparse
import logging
import os
import socket
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]

import requests
from dotenv import load_dotenv

from inviter.audit_log import append_audit_logs
from inviter.browser_inviter import CanvaBrowserError, send_invites_via_chrome

BASE_DIR = Path(__file__).resolve().parent


def _setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("canva_worker")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        if sys.stdout is not None:
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(fmt)
            logger.addHandler(sh)
    return logger


def _acquire_single_instance_lock(lock_path: Path) -> Optional[Any]:
    """Prevent multiple local worker processes from racing on Chrome/CDP port 9222."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    if msvcrt is not None:
        try:
            fh.seek(0)
            fh.write(b"1")
            fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            try:
                fh.close()
            except Exception:
                pass
            return None
    return fh


def process_one_job(
    *,
    render_url: str,
    app_secret: str,
    worker_name: str,
    profile_dir: Path,
    local_cookies_file: Optional[str],
    background_window: bool,
    logs_dir: Path,
    logger: logging.Logger,
    session: Optional[requests.Session] = None,
) -> bool:
    """Poll Render once for a pending job, execute it locally in Chrome, and report results.

    Returns True if a job was claimed and processed, False if the queue was empty.
    """
    http = session or requests.Session()
    base = render_url.rstrip("/")
    headers = {"X-App-Secret": app_secret, "Content-Type": "application/json"}

    resp = http.get(
        f"{base}/api/jobs/next",
        headers=headers,
        params={"worker": worker_name},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    job = data.get("job")
    if not job:
        return False

    job_id = str(job["id"])
    emails: list[str] = list(job.get("emails") or [])
    dry_run = bool(job.get("dry_run", False))
    skip_role_check = bool(job.get("skip_role_check", False))
    job_cookies_json = job.get("cookies_json")

    cookies_file_to_use: Optional[str] = None
    if not job_cookies_json and local_cookies_file and Path(local_cookies_file).exists():
        cookies_file_to_use = local_cookies_file

    logger.info(
        "Claimed job %s (%d email(s), dry_run=%s, cookies_source=%s)",
        job_id,
        len(emails),
        dry_run,
        "render" if job_cookies_json else ("local_file" if cookies_file_to_use else "chrome_profile"),
    )

    cdp_url = os.getenv("CANVA_CDP_URL", "").strip() or None
    temp_chrome_proc: Optional[subprocess.Popen] = None

    if cdp_url:
        try:
            requests.get(f"{cdp_url.rstrip('/')}/json/version", timeout=1.5)
        except Exception:
            chrome_exe = os.getenv(
                "CANVA_CHROME_EXE",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            )
            if Path(chrome_exe).exists():
                parsed_cdp = urlparse(cdp_url)
                cdp_port = parsed_cdp.port or 9222
                prof = Path(profile_dir)
                prof.mkdir(parents=True, exist_ok=True)
                chrome_args = [
                    chrome_exe,
                    f"--remote-debugging-port={cdp_port}",
                    f"--user-data-dir={prof}",
                    "--window-size=800,600",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                if background_window:
                    chrome_args.append("--window-position=-32000,-32000")
                creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                temp_chrome_proc = subprocess.Popen(
                    chrome_args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flags,
                )
                for _ in range(16):
                    time.sleep(0.5)
                    try:
                        if requests.get(f"{cdp_url.rstrip('/')}/json/version", timeout=1.0).status_code == 200:
                            break
                    except Exception:
                        pass

    try:
        records = send_invites_via_chrome(
            emails,
            profile_dir=profile_dir,
            cdp_url=cdp_url,
            cookies_file=cookies_file_to_use,
            cookies_json_text=job_cookies_json,
            headless=False,
            background_window=background_window,
            browser_channel=os.getenv("CANVA_BROWSER_CHANNEL", "chrome"),
            dry_run=dry_run,
            require_student_role=not skip_role_check,
            wait_login=False,
            logs_dir=logs_dir,
        )
        append_audit_logs(
            records,
            jsonl_path=logs_dir / "invitations.jsonl",
            csv_path=logs_dir / "invitations.csv",
        )
        payload = {
            "status": "completed",
            "results": [asdict(r) for r in records],
        }
        logger.info("Job %s completed (%d record(s)).", job_id, len(records))
    except CanvaBrowserError as exc:
        logger.error("Job %s failed: %s", job_id, exc)
        payload = {"status": "failed", "error": str(exc)}
    except Exception as exc:
        logger.exception("Unexpected error on job %s", job_id)
        payload = {"status": "failed", "error": str(exc)}
    finally:
        if temp_chrome_proc is not None:
            try:
                temp_chrome_proc.terminate()
                temp_chrome_proc.wait(timeout=5)
            except Exception:
                try:
                    temp_chrome_proc.kill()
                except Exception:
                    pass
            logger.info("Closed background Chrome after job %s.", job_id)

    done = http.post(
        f"{base}/api/jobs/{job_id}/complete",
        headers=headers,
        json=payload,
        timeout=30,
    )
    done.raise_for_status()
    return True


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="Windows background worker for Render Canva queue")
    parser.add_argument(
        "--render-url",
        default=os.getenv("RENDER_URL", "https://canva-student-inviter.onrender.com"),
    )
    parser.add_argument("--secret", default=os.getenv("RENDER_APP_SECRET", ""))
    parser.add_argument(
        "--cookies-file",
        default=os.getenv("CANVA_COOKIES_FILE", ""),
        help="Optional local fallback cookies JSON path",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.getenv("WORKER_POLL_INTERVAL", "12")),
        help="Seconds between polls when idle",
    )
    parser.add_argument(
        "--visible",
        action="store_true",
        help="Show Chrome window visibly instead of running offscreen in the background",
    )
    parser.add_argument("--once", action="store_true", help="Process at most one cycle and exit")
    args = parser.parse_args(argv)

    if not args.secret.strip():
        print("Error: RENDER_APP_SECRET is required in .env or --secret.", file=sys.stderr)
        return 1

    logs_dir = BASE_DIR / os.getenv("CANVA_LOGS_DIR", "logs")
    profile_dir = BASE_DIR / os.getenv("CANVA_PROFILE_DIR", "canva_chrome_profile")
    logger = _setup_logging(logs_dir / "worker.log")
    lock_fh = _acquire_single_instance_lock(logs_dir / ".worker.lock")
    if lock_fh is None:
        logger.info("Another local worker instance is already running; exiting duplicate startup.")
        return 0
    worker_name = socket.gethostname() or "windows-pc"

    logger.info("Worker started (%s) -> polling %s", worker_name, args.render_url)

    while True:
        try:
            did_work = process_one_job(
                render_url=args.render_url,
                app_secret=args.secret.strip(),
                worker_name=worker_name,
                profile_dir=profile_dir,
                local_cookies_file=args.cookies_file.strip() or None,
                background_window=not args.visible,
                logs_dir=logs_dir,
                logger=logger,
            )
            if args.once:
                return 0
            # Drain immediately if a job was just processed; otherwise sleep interval.
            if not did_work:
                time.sleep(max(5, args.interval))
        except requests.RequestException as exc:
            logger.warning("Network/Render unreachable (will retry): %s", exc)
            if args.once:
                return 2
            time.sleep(max(10, args.interval))
        except KeyboardInterrupt:
            logger.info("Worker stopped by user.")
            return 0
        except Exception as exc:
            logger.exception("Unexpected worker cycle error (will retry): %s", exc)
            if args.once:
                return 2
            time.sleep(max(10, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
