from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import BrowserContext, Locator, Page, sync_playwright

from .audit_log import InviteRecord
from .config import CANVA_PEOPLE_SETTINGS_URL, CanvaUiSelectors, DEFAULT_UI_SELECTORS
from .cookies_utils import CookieFormatError, load_cookies_json, parse_cookies_json_text
from .validators import chunk_list


class CanvaBrowserError(RuntimeError):
    """Raised when Chrome automation cannot proceed."""


def _open_chrome_page(
    playwright,
    *,
    profile_dir: str | Path,
    cdp_url: Optional[str],
    cookies_file: Optional[str | Path] = None,
    cookies_json_text: Optional[str] = None,
    headless: bool = False,
    background_window: bool = False,
    browser_channel: Optional[str] = None,
    browser_engine: Optional[str] = None,
) -> tuple[object, BrowserContext, Page, bool]:
    browser = None
    close_context = True
    resolved_engine = (
        os.getenv("CANVA_BROWSER_ENGINE", "chromium").strip().lower()
        if browser_engine is None
        else browser_engine.strip().lower()
    ) or "chromium"

    if cdp_url:
        try:
            browser = playwright.chromium.connect_over_cdp(cdp_url)
        except Exception as exc:
            raise CanvaBrowserError(
                f"تعذر الاتصال بكروم على {cdp_url}: ({exc}). "
                "شغّل كروم أولاً عبر start_chrome_debug.cmd ثم أعد المحاولة، أو احذف --cdp-url لاستخدام ملف كروم المخصّص."
            ) from exc
        if not browser.contexts:
            raise CanvaBrowserError("Connected over CDP but Chrome has no open browser context.")
        context = browser.contexts[0]
        page = context.new_page()
        close_context = False
    elif resolved_engine in ("webkit", "firefox"):
        launcher = getattr(playwright, resolved_engine)
        try:
            browser = launcher.launch(headless=headless)
            context = browser.new_context(viewport={"width": 800, "height": 600})
        except Exception as exc:
            raise CanvaBrowserError(f"تعذر تشغيل المتصفح ({resolved_engine}): {exc}") from exc
        page = context.new_page()
    else:
        prof = Path(profile_dir)
        prof.mkdir(parents=True, exist_ok=True)
        resolved_channel = (
            os.getenv("CANVA_BROWSER_CHANNEL", "chrome").strip()
            if browser_channel is None
            else browser_channel.strip()
        ) or None
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--window-size=800,600",
        ]
        if background_window:
            launch_args.append("--window-position=-32000,-32000")
        if sys.platform.startswith("linux"):
            launch_args.extend(
                [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-site-isolation-trials",
                    "--disable-features=Translate,BackForwardCache,MediaRouter,OptimizationHints,IsolateOrigins,site-per-process",
                    "--disk-cache-size=1",
                    "--media-cache-size=1",
                    "--js-flags=--max-old-space-size=160",
                    "--renderer-process-limit=1",
                ]
            )

        # On Linux/Docker with injected cookies, use lightweight ephemeral context to stay within 512MB RAM.
        use_ephemeral = sys.platform.startswith("linux") and bool(cookies_json_text or cookies_file)
        if use_ephemeral:
            launch_kwargs: dict = {
                "headless": headless,
                "args": launch_args,
            }
            if resolved_channel:
                launch_kwargs["channel"] = resolved_channel
            try:
                browser = playwright.chromium.launch(**launch_kwargs)
                context = browser.new_context(viewport={"width": 800, "height": 600})
            except Exception as exc:
                raise CanvaBrowserError(f"تعذر تشغيل المتصفح: {exc}") from exc
            page = context.new_page()
        else:
            # Persistent profile keeps Canva assets & session cached across restarts.
            launch_kwargs = {
                "user_data_dir": str(prof),
                "headless": headless,
                "viewport": {"width": 800, "height": 600},
                "args": launch_args,
            }
            if resolved_channel:
                launch_kwargs["channel"] = resolved_channel

            try:
                context = playwright.chromium.launch_persistent_context(**launch_kwargs)
            except Exception as exc:
                raise CanvaBrowserError(f"تعذر تشغيل المتصفح: {exc}") from exc
            page = context.pages[0] if context.pages else context.new_page()

    if cookies_json_text and cookies_json_text.strip():
        try:
            context.add_cookies(
                parse_cookies_json_text(cookies_json_text, source_label="cookies JSON input")
            )
        except CookieFormatError as exc:
            raise CanvaBrowserError(str(exc)) from exc
    elif cookies_file:
        try:
            context.add_cookies(load_cookies_json(cookies_file))
        except CookieFormatError as exc:
            raise CanvaBrowserError(str(exc)) from exc

    return browser, context, page, close_context


def _first_visible(page: Page, selectors: tuple[str, ...], timeout_ms: int = 2500) -> Optional[Locator]:
    """Return the first genuinely visible locator matching any selector."""
    for sel in selectors:
        loc = page.locator(sel).locator("visible=true").first
        try:
            loc.wait_for(state="visible", timeout=timeout_ms)
            return loc
        except Exception:
            continue
    return None


def _find_matching_selector(page: Page, selectors: tuple[str, ...], timeout_ms: int = 4000) -> Optional[str]:
    """Return the first selector string that has at least one visible element."""
    for sel in selectors:
        loc = page.locator(sel).locator("visible=true").first
        try:
            loc.wait_for(state="visible", timeout=timeout_ms)
            return sel
        except Exception:
            continue
    return None


def _ensure_row_student_role(
    page: Page,
    row_index: int,
    selectors: CanvaUiSelectors,
) -> bool:
    """Ensure the role dropdown for row_index is set to Student/طالب/متعلم."""
    role_sel = _find_matching_selector(page, selectors.role_dropdowns, timeout_ms=2000)
    if role_sel is None:
        return False

    dropdowns = page.locator(role_sel).locator("visible=true")
    count = dropdowns.count()
    if count == 0:
        return False
    dropdown = dropdowns.nth(min(row_index, count - 1))

    tag_name = dropdown.evaluate("el => el.tagName.toLowerCase()")
    if tag_name == "select":
        selected_text = dropdown.evaluate("el => el.options[el.selectedIndex]?.textContent || ''").lower()
        if any(tok in selected_text for tok in ("student", "طالب", "متعلم")):
            return True
        matched_val = dropdown.evaluate(
            """el => {
                for (const opt of el.options) {
                    const t = (opt.textContent || '').toLowerCase();
                    if (t.includes('student') || t.includes('طالب') || t.includes('متعلم')) {
                        return opt.value;
                    }
                }
                return null;
            }"""
        )
        if matched_val is not None:
            dropdown.select_option(matched_val)
            return True
        return False

    current_label = (dropdown.inner_text() or "").strip().lower()
    if any(tok in current_label for tok in ("student", "طالب", "متعلم")):
        return True

    dropdown.click()
    time.sleep(0.4)
    opt = _first_visible(page, selectors.student_role_options, timeout_ms=2500)
    if opt is not None:
        opt.click()
        time.sleep(0.3)
        return True
    return False


def _dump_ui_diagnostics(page: Page, out_dir: Path, prefix: str = "ui_diagnostic") -> tuple[Path, Path]:
    """Capture a screenshot and visible interactive elements to help calibrate selectors."""
    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / f"{prefix}.png"
    json_path = out_dir / f"{prefix}_elements.json"

    try:
        page.screenshot(path=str(png_path), full_page=False)
    except Exception:
        pass

    elements: list[dict[str, str]] = []
    try:
        raw = page.evaluate(
            """() => {
                const nodes = document.querySelectorAll("button, a, input, textarea, select, [role='button'], [role='combobox'], [role='option'], [role='menuitem']");
                const out = [];
                for (const el of nodes) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 && rect.height === 0) continue;
                    out.push({
                        tag: el.tagName.toLowerCase(),
                        role: el.getAttribute("role") || "",
                        type: el.getAttribute("type") || "",
                        ariaLabel: el.getAttribute("aria-label") || "",
                        placeholder: el.getAttribute("placeholder") || "",
                        text: (el.innerText || el.textContent || "").trim().slice(0, 120)
                    });
                }
                return out;
            }"""
        )
        if isinstance(raw, list):
            elements = raw
    except Exception:
        pass

    json_path.write_text(json.dumps(elements, ensure_ascii=False, indent=2), encoding="utf-8")
    return png_path, json_path


def _ensure_logged_in(
    page: Page,
    selectors: CanvaUiSelectors,
    wait_login: bool,
    logs_dir: Optional[Path] = None,
) -> None:
    """Wait for the user to log in manually if Canva shows login or anti-bot verification."""
    page.goto(CANVA_PEOPLE_SETTINGS_URL, wait_until="domcontentloaded", timeout=60000)

    def _looks_authenticated(wait_ms: int = 15000) -> bool:
        deadline = time.time() + (wait_ms / 1000.0)
        retried_issue = False
        while True:
            url = page.url.lower()
            if any(tok in url for tok in ("/login", "/signup", "challenges.cloudflare.com")):
                return False
            if _first_visible(page, selectors.invite_open_buttons, timeout_ms=150) is not None:
                return True
            if not retried_issue:
                try:
                    txt = (page.inner_text("body") or "").lower()
                    if "there was an issue on our end" in txt:
                        retried_issue = True
                        time.sleep(2.0)
                        page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    pass
            if time.time() >= deadline:
                return False
            time.sleep(0.4)

    if _looks_authenticated(wait_ms=45000 if sys.platform.startswith("linux") else 15000):
        return

    if not wait_login or not sys.stdin.isatty():
        title = ""
        snippet = ""
        try:
            title = page.title()
            snippet = " ".join((page.inner_text("body") or "").split())[:220]
        except Exception:
            pass
        if logs_dir is not None:
            _dump_ui_diagnostics(page, logs_dir, prefix="login_not_ready")
        raise CanvaBrowserError(
            f"Canva People page is not ready (url={page.url!r}, title={title!r}, body={snippet!r}). "
            "Log into Canva in Chrome first, or refresh CANVA_COOKIES_JSON."
        )

    print(
        "\n[!] الرجاء إتمام تسجيل الدخول في كانفا (أو أي تحقق أمني) داخل نافذة كروم المفتوحة،\n"
        "    والتأكد من ظهور صفحة Settings -> People، ثم اضغط Enter هنا للمتابعة..."
    )
    input()
    if "/settings/people" not in page.url.lower():
        page.goto(CANVA_PEOPLE_SETTINGS_URL, wait_until="domcontentloaded", timeout=60000)
        time.sleep(2.0)


def calibrate_canva_ui(
    *,
    profile_dir: str | Path = "canva_chrome_profile",
    cdp_url: Optional[str] = None,
    cookies_file: Optional[str | Path] = None,
    headless: bool = False,
    selectors: CanvaUiSelectors = DEFAULT_UI_SELECTORS,
    logs_dir: str | Path = "logs",
) -> tuple[Path, Path]:
    """Open Canva People settings in Chrome and dump live interactive elements for selector verification."""
    with sync_playwright() as p:
        browser, context, page, close_context = _open_chrome_page(
            p,
            profile_dir=profile_dir,
            cdp_url=cdp_url,
            cookies_file=cookies_file,
            headless=headless,
        )

        try:
            _ensure_logged_in(page, selectors, wait_login=True, logs_dir=Path(logs_dir))
            return _dump_ui_diagnostics(page, Path(logs_dir), prefix="ui_calibrate")
        finally:
            if close_context:
                context.close()
                if browser is not None:
                    browser.close()
            elif browser is not None:
                browser.close()


CANVA_INVITE_CREATE_PATH = "/_ajax/invitation/brand/invitations/create"


def parse_canva_invite_create_response(body_text: str) -> dict[str, str]:
    """Parse Canva's brand/invitations/create JSON response into {email_lower: join_url}."""
    confirmed: dict[str, str] = {}
    if not body_text or not body_text.strip():
        return confirmed
    try:
        payload = json.loads(body_text)
    except json.JSONDecodeError:
        return confirmed
    items = payload.get("A") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return confirmed
    for item in items:
        if not isinstance(item, dict):
            continue
        email = str(item.get("A") or "").strip().lower()
        if not email or "@" not in email:
            continue
        join_url = str(item.get("M") or "").strip()
        confirmed[email] = join_url
    return confirmed


def _wait_for_invite_submission(
    page: Page,
    batch: list[str],
    api_events: list[dict[str, object]],
    *,
    logs_dir: Path,
    batch_idx: int,
    timeout_s: float = 25.0,
) -> tuple[dict[str, str], str]:
    """Wait until Canva confirms invite creation via API response or UI toast."""
    expected = {addr.strip().lower() for addr in batch}
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for ev in list(api_events):
            status = int(ev.get("status") or 0)
            body = str(ev.get("body") or "")
            if status != 200:
                png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix=f"send_api_error_batch_{batch_idx}")
                snippet = " ".join(body.split())[:220]
                raise CanvaBrowserError(
                    f"Canva rejected invite batch {batch_idx} (HTTP {status}): {snippet}. "
                    f"Diagnostics: {png_p}, {json_p}."
                )
            parsed = parse_canva_invite_create_response(body)
            if parsed:
                missing = sorted(expected - set(parsed.keys()))
                if not missing:
                    # Let the UI dialog finish closing cleanly before returning or closing Chrome.
                    ui_deadline = time.time() + 3.0
                    while time.time() < ui_deadline:
                        if page.locator("div[role='dialog']").count() == 0:
                            break
                        time.sleep(0.2)
                    return parsed, f"Confirmed via Canva API (HTTP {status})"
                png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix=f"send_partial_batch_{batch_idx}")
                raise CanvaBrowserError(
                    f"Canva API returned HTTP 200 but did not confirm email(s): {', '.join(missing)}. "
                    f"Diagnostics: {png_p}, {json_p}."
                )

        try:
            alerts = page.evaluate(
                """() => Array.from(document.querySelectorAll('[role=alert], [role=status], [aria-live]'))
                    .map(e => (e.innerText || '').trim().toLowerCase())
                    .filter(Boolean)"""
            )
            joined = " | ".join(alerts) if isinstance(alerts, list) else ""
        except Exception:
            joined = ""

        if joined and page.locator("div[role='dialog']").count() == 0:
            if all(f"invitation sent to {e}" in joined for e in expected):
                time.sleep(0.8)
                return {}, "Confirmed via Canva UI toast"
            if "invitations sent" in joined:
                time.sleep(0.8)
                return {}, "Confirmed via Canva UI toast"

        time.sleep(0.25)

    png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix=f"send_unconfirmed_batch_{batch_idx}")
    raise CanvaBrowserError(
        f"Timed out after {int(timeout_s)}s waiting for Canva to confirm invite batch {batch_idx} "
        f"({', '.join(batch)}). Diagnostics: {png_p}, {json_p}."
    )


def _fill_and_submit_batches(
    page: Page,
    batches: list[list[str]],
    *,
    selectors: CanvaUiSelectors,
    logs_dir: Path,
    delay_seconds: float,
    dry_run: bool,
    require_student_role: bool,
) -> list[InviteRecord]:
    """Shared modal-fill and submit loop for both CLI and warm server sessions."""
    results: list[InviteRecord] = []
    for batch_idx, batch in enumerate(batches, start=1):
        open_btn = _first_visible(page, selectors.invite_open_buttons, timeout_ms=6000)
        if open_btn is None:
            png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix="no_invite_btn")
            raise CanvaBrowserError(
                f"Could not find 'Invite people' button. Diagnostics saved to {png_p} and {json_p}."
            )
        open_btn.click()
        time.sleep(1.0)

        email_sel = _find_matching_selector(page, selectors.email_inputs, timeout_ms=4000)
        if email_sel is None:
            png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix="no_email_input")
            raise CanvaBrowserError(
                f"Could not find email input inside invite dialog. Diagnostics: {png_p}, {json_p}."
            )

        all_rows_student = True
        for row_idx, addr in enumerate(batch):
            inputs_loc = page.locator(email_sel).locator("visible=true")
            # Wait briefly for Canva to render the next empty row input after the previous fill.
            deadline = time.time() + 4.0
            while inputs_loc.count() <= row_idx and time.time() < deadline:
                time.sleep(0.15)

            if inputs_loc.count() <= row_idx:
                png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix="missing_email_row")
                raise CanvaBrowserError(
                    f"Expected email input row #{row_idx + 1} for {addr}, found {inputs_loc.count()}. "
                    f"Diagnostics: {png_p}, {json_p}."
                )

            row_input = inputs_loc.nth(row_idx)
            row_input.click()
            row_input.fill(addr)
            time.sleep(0.25)

            row_role_ok = _ensure_row_student_role(page, row_idx, selectors)
            if not row_role_ok:
                all_rows_student = False
            if require_student_role and not row_role_ok:
                png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix="role_not_found")
                raise CanvaBrowserError(
                    f"Could not confirm 'Student / متعلم' role on row #{row_idx + 1} ({addr}). "
                    f"Aborted before sending. Diagnostics: {png_p}, {json_p}. "
                    "Pass --skip-role-check if your UI already defaults to Student."
                )

        if dry_run:
            logs_dir.mkdir(parents=True, exist_ok=True)
            preview_png = logs_dir / f"dry_run_batch_{batch_idx}.png"
            page.screenshot(path=str(preview_png))
            for addr in batch:
                results.append(
                    InviteRecord(
                        email=addr,
                        mode="browser",
                        role="student" if all_rows_student else "default",
                        status="dry_run",
                        detail=f"Preview saved to {preview_png}",
                    )
                )
            # Close modal with Escape before next batch if any
            page.keyboard.press("Escape")
            time.sleep(0.5)
            continue

        send_btn = _first_visible(page, selectors.send_buttons, timeout_ms=4000)
        if send_btn is None:
            png_p, json_p = _dump_ui_diagnostics(page, logs_dir, prefix="no_send_btn")
            raise CanvaBrowserError(
                f"Could not find Send button in invite dialog. Diagnostics: {png_p}, {json_p}."
            )

        api_events: list[dict[str, object]] = []

        def _on_invite_response(resp) -> None:
            try:
                req = resp.request
                if req.method != "POST":
                    return
                if CANVA_INVITE_CREATE_PATH not in resp.url:
                    return
                body_text = ""
                try:
                    body_text = resp.text()
                except Exception:
                    pass
                api_events.append({"status": resp.status, "body": body_text})
            except Exception:
                pass

        page.on("response", _on_invite_response)
        try:
            send_btn.click()
            confirmed_links, confirm_detail = _wait_for_invite_submission(
                page,
                batch,
                api_events,
                logs_dir=logs_dir,
                batch_idx=batch_idx,
                timeout_s=25.0,
            )
        finally:
            try:
                page.remove_listener("response", _on_invite_response)
            except Exception:
                pass

        for addr in batch:
            results.append(
                InviteRecord(
                    email=addr,
                    mode="browser",
                    role="student" if all_rows_student else "default",
                    status="sent",
                    detail=f"Batch {batch_idx} — {confirm_detail}",
                    invitation_url=confirmed_links.get(addr.strip().lower(), ""),
                )
            )

        if batch_idx < len(batches) and delay_seconds > 0:
            time.sleep(delay_seconds)

    return results


def send_invites_via_chrome(
    emails: list[str],
    *,
    profile_dir: str | Path = "canva_chrome_profile",
    cdp_url: Optional[str] = None,
    cookies_file: Optional[str | Path] = None,
    cookies_json_text: Optional[str] = None,
    headless: bool = False,
    background_window: bool = False,
    browser_channel: Optional[str] = None,
    batch_size: int = 20,
    delay_seconds: float = 3.0,
    dry_run: bool = False,
    require_student_role: bool = True,
    wait_login: bool = True,
    selectors: CanvaUiSelectors = DEFAULT_UI_SELECTORS,
    logs_dir: str | Path = "logs",
) -> list[InviteRecord]:
    """Automate Google Chrome / Chromium via Playwright to send Canva Education student invites."""
    if not emails:
        return []

    log_path = Path(logs_dir)
    batches = chunk_list(emails, batch_size)

    with sync_playwright() as p:
        browser, context, page, close_context = _open_chrome_page(
            p,
            profile_dir=profile_dir,
            cdp_url=cdp_url,
            cookies_file=cookies_file,
            cookies_json_text=cookies_json_text,
            headless=headless,
            background_window=background_window,
            browser_channel=browser_channel,
        )

        try:
            _ensure_logged_in(page, selectors, wait_login=wait_login, logs_dir=log_path)
            return _fill_and_submit_batches(
                page,
                batches,
                selectors=selectors,
                logs_dir=log_path,
                delay_seconds=delay_seconds,
                dry_run=dry_run,
                require_student_role=require_student_role,
            )
        finally:
            if close_context:
                context.close()
                if browser is not None:
                    browser.close()
            elif browser is not None:
                browser.close()


class WarmCanvaSession:
    """Thread-affine warm Chrome session controller (call from one dedicated worker thread)."""

    def __init__(
        self,
        *,
        profile_dir: str | Path = "canva_chrome_profile",
        cookies_file: Optional[str | Path] = None,
        cookies_json_text: Optional[str] = None,
        headless: bool = False,
        browser_channel: Optional[str] = None,
        selectors: CanvaUiSelectors = DEFAULT_UI_SELECTORS,
        logs_dir: str | Path = "logs",
    ) -> None:
        self.profile_dir = Path(profile_dir)
        self.cookies_file = cookies_file
        self.cookies_json_text = cookies_json_text
        self.headless = headless
        self.browser_channel = browser_channel
        self.selectors = selectors
        self.logs_dir = Path(logs_dir)
        self._pw = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self.warmed: bool = False

    @property
    def is_open(self) -> bool:
        return self._context is not None and self._page is not None and not self._page.is_closed()

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None
        self.warmed = False

    def warm_up(
        self,
        *,
        cookies_json_text: Optional[str] = None,
        cookies_file: Optional[str | Path] = None,
    ) -> None:
        """Start Chrome once, load Canva People settings, and keep page idle until an invite arrives."""
        eff_cookies_text = cookies_json_text if cookies_json_text is not None else self.cookies_json_text
        eff_cookies_file = cookies_file if cookies_file is not None else self.cookies_file

        if not self.is_open:
            self._pw = sync_playwright().start()
            _, self._context, self._page, _ = _open_chrome_page(
                self._pw,
                profile_dir=self.profile_dir,
                cdp_url=None,
                cookies_file=eff_cookies_file,
                cookies_json_text=eff_cookies_text,
                headless=self.headless,
                browser_channel=self.browser_channel,
            )
            _ensure_logged_in(self._page, self.selectors, wait_login=False, logs_dir=self.logs_dir)
        else:
            if eff_cookies_text and eff_cookies_text.strip():
                self._context.add_cookies(
                    parse_cookies_json_text(eff_cookies_text, source_label="cookies JSON input")
                )
            elif eff_cookies_file:
                self._context.add_cookies(load_cookies_json(eff_cookies_file))
            if "/settings/people" not in self._page.url.lower():
                _ensure_logged_in(self._page, self.selectors, wait_login=False, logs_dir=self.logs_dir)

        self.warmed = True

    def send_invites(
        self,
        emails: list[str],
        *,
        cookies_json_text: Optional[str] = None,
        batch_size: int = 20,
        delay_seconds: float = 3.0,
        dry_run: bool = False,
        require_student_role: bool = True,
        close_after: bool = True,
    ) -> list[InviteRecord]:
        """Use the warmed Chrome session (or open if closed) to send invites, then optionally shut Chrome down."""
        if not emails:
            return []

        try:
            self.warm_up(cookies_json_text=cookies_json_text)
            assert self._page is not None
            return _fill_and_submit_batches(
                self._page,
                chunk_list(emails, batch_size),
                selectors=self.selectors,
                logs_dir=self.logs_dir,
                delay_seconds=delay_seconds,
                dry_run=dry_run,
                require_student_role=require_student_role,
            )
        finally:
            if close_after:
                self.close()
