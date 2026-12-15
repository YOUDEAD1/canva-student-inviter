from __future__ import annotations

import argparse
import os
import sys
from typing import Optional

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from .admin_api_inviter import CanvaAdminApiError, send_invites_via_admin_api
from .audit_log import InviteRecord, append_audit_logs
from .browser_inviter import CanvaBrowserError, calibrate_canva_ui, send_invites_via_chrome
from .validators import collect_emails

console = Console()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="canva-student-inviter",
        description="Send Canva student/learner invitations to emails given on the command line.",
    )
    parser.add_argument(
        "emails",
        nargs="*",
        help="Student emails (space or comma separated, e.g. a@school.edu b@school.edu)",
    )
    parser.add_argument(
        "--file",
        "-f",
        default=None,
        help="Optional text file containing one email per line",
    )
    parser.add_argument(
        "--mode",
        choices=("browser", "admin-api"),
        default="browser",
        help="Sending backend: browser (default, Chrome session) or admin-api (Enterprise/Districts/Campus)",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.getenv("CANVA_PROFILE_DIR", "canva_chrome_profile"),
        help="Chrome persistent profile directory used in browser mode",
    )
    parser.add_argument(
        "--cdp-url",
        default=os.getenv("CANVA_CDP_URL", "") or None,
        help="Attach to an already-running Chrome debug session (e.g. http://127.0.0.1:9222)",
    )
    parser.add_argument(
        "--cookies-file",
        default=os.getenv("CANVA_COOKIES_FILE", "") or None,
        help="Path to exported Canva cookies JSON (e.g. from Cookie-Editor)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chrome invisibly in the background (headless mode)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=20,
        help="Emails per invite dialog submission in browser mode (default: 20)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=3.0,
        help="Seconds between batches or API calls",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fill the emails and verify UI/payload without actually sending invitations",
    )
    parser.add_argument(
        "--skip-role-check",
        action="store_true",
        help="Allow sending even if no Student role dropdown was detected",
    )
    parser.add_argument(
        "--no-wait-login",
        action="store_true",
        help="Fail immediately instead of pausing for manual login in Chrome",
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="Open Canva People page in Chrome and dump live UI elements to logs/ for selector verification",
    )
    parser.add_argument(
        "--api-role",
        default="member",
        help="Role field sent to Canva Admin API in admin-api mode (default: member)",
    )
    parser.add_argument(
        "--logs-dir",
        default="logs",
        help="Directory for audit logs and UI diagnostics (default: logs)",
    )
    return parser


def _print_results(records: list[InviteRecord]) -> None:
    if not records:
        return
    table = Table(title="نتائج إرسال دعوات كانفا", show_lines=True, expand=True)
    table.add_column("البريد الإلكتروني", style="cyan")
    table.add_column("الوضع", style="magenta", width=10)
    table.add_column("الدور", style="green", width=10)
    table.add_column("الحالة", width=10)
    table.add_column("التفاصيل", style="dim", overflow="fold")

    for r in records:
        color = "green" if r.status == "sent" else ("yellow" if r.status == "dry_run" else "red")
        table.add_row(r.email, r.mode, r.role, f"[{color}]{r.status}[/{color}]", r.detail)
    console.print(table)


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.calibrate:
        try:
            png_p, json_p = calibrate_canva_ui(
                profile_dir=args.profile_dir,
                cdp_url=args.cdp_url,
                cookies_file=args.cookies_file,
                headless=args.headless,
                logs_dir=args.logs_dir,
            )
            console.print(f"[green]تم حفظ فحص واجهة كانفا:[/green] {png_p} و {json_p}")
            return 0
        except CanvaBrowserError as exc:
            console.print(f"[red]تعذر المعايرة:[/red] {exc}")
            return 2

    try:
        emails = collect_emails(args.emails, file_path=args.file)
    except (ValueError, FileNotFoundError) as exc:
        console.print(f"[red]خطأ في الإيميلات:[/red] {exc}")
        return 1

    if not emails:
        parser.print_help()
        console.print("\n[yellow]أدخل بريداً إلكترونياً واحداً على الأقل في سطر الأوامر أو عبر --file.[/yellow]")
        return 1

    console.print(f"[cyan]عدد الإيميلات الجاهزة ({len(emails)}):[/cyan] {', '.join(emails)}")

    try:
        if args.mode == "admin-api":
            records = send_invites_via_admin_api(
                emails,
                access_token=os.getenv("CANVA_ACCESS_TOKEN", ""),
                team_id=os.getenv("CANVA_TEAM_ID", ""),
                role=args.api_role,
                delay_seconds=args.delay,
                dry_run=args.dry_run,
            )
        else:
            records = send_invites_via_chrome(
                emails,
                profile_dir=args.profile_dir,
                cdp_url=args.cdp_url,
                cookies_file=args.cookies_file,
                headless=args.headless,
                batch_size=args.batch_size,
                delay_seconds=args.delay,
                dry_run=args.dry_run,
                require_student_role=not args.skip_role_check,
                wait_login=not args.no_wait_login,
                logs_dir=args.logs_dir,
            )
    except (CanvaBrowserError, CanvaAdminApiError) as exc:
        console.print(f"[red]توقف التنفيذ:[/red] {exc}")
        return 2
    except KeyboardInterrupt:
        console.print("\n[yellow]تم الإلغاء بطلبك.[/yellow]")
        return 130

    append_audit_logs(
        records,
        jsonl_path=f"{args.logs_dir}/invitations.jsonl",
        csv_path=f"{args.logs_dir}/invitations.csv",
    )
    _print_results(records)
    has_failure = any(r.status == "failed" for r in records)
    return 1 if has_failure else 0
