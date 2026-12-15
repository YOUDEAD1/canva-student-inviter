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
from .validators import chunk_list


class CanvaBrowserError(RuntimeError):
    """Raised when Chrome automation cannot proceed."""


def parse_cookies_json_text(raw_text: str, source_label: str = "cookies JSON") -> list[dict]:
    """Parse and normalize exported browser cookies JSON text safely."""
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CanvaBrowserError(f"Invalid JSON in {source_label}: {exc}") from exc

    if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
        items = raw["cookies"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise CanvaBrowserError("Cookies JSON must be a list of cookie objects or {'cookies': [...]}.")

    normalized: list[dict] = []
    same_site_map = {
        "no_restriction": "None",
        "none": "None",
        "lax": "Lax",
        "strict": "Strict",
    }
    for c in items:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name", "")).strip()
        value = str(c.get("value", ""))
        domain = str(c.get("domain", "")).strip()
        if not name or not domain:
            continue
        entry: dict = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", False)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        exp = c.get("expirationDate", c.get("expires"))
        if isinstance(exp, (int, float)) and exp > 0:
            entry["expires"] = float(exp)
        ss = str(c.get("sameSite") or "").strip().lower()
        if ss in same_site_map:
            entry["sameSite"] = same_site_map[ss]
        normalized.append(entry)

    if not normalized:
        raise CanvaBrowserError(f"No valid cookie entries found in {source_label}.")
    return normalized


def load_cookies_json(cookies_file: str | Path) -> list[dict]:
    """Load exported browser cookies JSON file (e.g. Cookie-Editor / Playwright format)."""
    path = Path(cookies_file)
    if not path.exists():
        raise CanvaBrowserError(f"Cookies file not found: {path}")
    return parse_cookies_json_text(path.read_text(encoding="utf-8"), source_label=str(path))


def _open_chrome_page(
    playwright,
    *,
    profile_dir: str | Path,
    cdp_url: Optional[str],
    cookies_file: Optional[str | Path] = None,
    cookies_json_text: Optional[str] = None,
    headless: bool = False,
    browser_channel: Optional[str] = None,
) -> tuple[object, BrowserContext, Page, bool]:
    browser = None
    close_context = True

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
    else:
        prof = Path(profile_dir)
        prof.mkdir(parents=True, exist_ok=True)
        resolved_channel = (
            os.getenv("CANVA_BROWSER_CHANNEL", "chrome").strip()
            if browser_channel is None
            else browser_channel.strip()
        ) or None
        launch_args = ["--disable-blink-features=AutomationControlled"]
        if sys.platform.startswith("linux"):
            launch_args.extend(
                [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-features=Translate,BackForwardCache,MediaRouter,OptimizationHints",
                    "--disk-cache-size=1",
                    "--media-cache-size=1",
                    "--js-flags=--max-old-space-size=192",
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
                context = browser.new_context(viewport={"width": 1024, "height": 720})
            except Exception as exc:
                raise CanvaBrowserError(f"تعذر تشغيل المتصفح: {exc}") from exc
            page = context.new_page()
        else:
            launch_kwargs = {
                "user_data_dir": str(prof),
                "headless": headless,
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
        context.add_cookies(
            parse_cookies_json_text(cookies_json_text, source_label="cookies JSON input")
        )
    elif cookies_file:
        context.add_cookies(load_cookies_json(cookies_file))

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


def send_invites_via_chrome(
    emails: list[str],
    *,
    profile_dir: str | Path = "canva_chrome_profile",
    cdp_url: Optional[str] = None,
    cookies_file: Optional[str | Path] = None,
    cookies_json_text: Optional[str] = None,
    headless: bool = False,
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
    results: list[InviteRecord] = []

    with sync_playwright() as p:
        browser, context, page, close_context = _open_chrome_page(
            p,
            profile_dir=profile_dir,
            cdp_url=cdp_url,
            cookies_file=cookies_file,
            cookies_json_text=cookies_json_text,
            headless=headless,
            browser_channel=browser_channel,
        )

        try:
            _ensure_logged_in(page, selectors, wait_login=wait_login, logs_dir=log_path)

            for batch_idx, batch in enumerate(batches, start=1):
                open_btn = _first_visible(page, selectors.invite_open_buttons, timeout_ms=6000)
                if open_btn is None:
                    png_p, json_p = _dump_ui_diagnostics(page, log_path, prefix="no_invite_btn")
                    raise CanvaBrowserError(
                        f"Could not find 'Invite people' button. Diagnostics saved to {png_p} and {json_p}."
                    )
                open_btn.click()
                time.sleep(1.0)

                email_sel = _find_matching_selector(page, selectors.email_inputs, timeout_ms=4000)
                if email_sel is None:
                    png_p, json_p = _dump_ui_diagnostics(page, log_path, prefix="no_email_input")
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
                        png_p, json_p = _dump_ui_diagnostics(page, log_path, prefix="missing_email_row")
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
                        png_p, json_p = _dump_ui_diagnostics(page, log_path, prefix="role_not_found")
                        raise CanvaBrowserError(
                            f"Could not confirm 'Student / متعلم' role on row #{row_idx + 1} ({addr}). "
                            f"Aborted before sending. Diagnostics: {png_p}, {json_p}. "
                            "Pass --skip-role-check if your UI already defaults to Student."
                        )

                if dry_run:
                    log_path.mkdir(parents=True, exist_ok=True)
                    preview_png = log_path / f"dry_run_batch_{batch_idx}.png"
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
                    png_p, json_p = _dump_ui_diagnostics(page, log_path, prefix="no_send_btn")
                    raise CanvaBrowserError(
                        f"Could not find Send button in invite dialog. Diagnostics: {png_p}, {json_p}."
                    )

                send_btn.click()
                time.sleep(2.0)

                for addr in batch:
                    results.append(
                        InviteRecord(
                            email=addr,
                            mode="browser",
                            role="student" if all_rows_student else "default",
                            status="sent",
                            detail=f"Batch {batch_idx} submitted via Chrome",
                        )
                    )

                if batch_idx < len(batches) and delay_seconds > 0:
                    time.sleep(delay_seconds)

            return results
        finally:
            if close_context:
                context.close()
                if browser is not None:
                    browser.close()
            elif browser is not None:
                browser.close()
