from __future__ import annotations

from dataclasses import dataclass

# Documented Canva web settings URL for People & invitations (Canva Help Center).
CANVA_PEOPLE_SETTINGS_URL = "https://www.canva.com/settings/people"

# Documented Canva Admin API endpoint (Canva Enterprise / Districts / Campus only).
# Source: canva.dev Admin API documentation.
CANVA_ADMIN_INVITE_URL_TEMPLATE = "https://api.canva.com/admin/v1/teams/{team_id}/invitations"


@dataclass(frozen=True)
class CanvaUiSelectors:
    """UI locator candidates for Canva's Settings -> People invite modal.

    PROVENANCE: English Canva for Education UI verified live on 2026-12-15
    via logs/ui_calibrate.png and logs/dry_run_batch_1.png.
    Arabic labels remain heuristic fallbacks for Arabic-locale accounts.
    """

    # Button that opens the invite modal on /settings/people (English & Arabic labels).
    invite_open_buttons: tuple[str, ...] = (
        "button:has-text('Invite people')",
        "button:has-text('Invite members')",
        "button:has-text('دعوة أشخاص')",
        "button:has-text('دعوة أعضاء')",
        "button:has-text('دعوة')",
    )

    # Per-row email inputs inside the invite modal.
    email_inputs: tuple[str, ...] = (
        "div[role='dialog'] input[placeholder*='Enter email address' i]",
        "div[role='dialog'] input[placeholder*='email' i]",
        "div[role='dialog'] input[placeholder*='بريد' i]",
        "div[role='dialog'] input[type='email']",
        "div[role='dialog'] textarea",
    )

    # Per-row role dropdown inside the invite modal.
    role_dropdowns: tuple[str, ...] = (
        "div[role='dialog'] button[aria-haspopup='listbox']",
        "div[role='dialog'] [role='combobox']",
        "div[role='dialog'] select",
        "div[role='dialog'] button:has-text('Student')",
        "div[role='dialog'] button:has-text('Teacher')",
        "div[role='dialog'] button:has-text('Member')",
    )

    # Student / Learner role option text candidates.
    student_role_options: tuple[str, ...] = (
        "[role='option']:has-text('Student')",
        "[role='menuitem']:has-text('Student')",
        "[role='option']:has-text('طالب')",
        "[role='option']:has-text('متعلم')",
        "[role='menuitem']:has-text('طالب')",
        "[role='menuitem']:has-text('متعلم')",
        "button:has-text('Student')",
        "button:has-text('طالب')",
        "button:has-text('متعلم')",
    )

    # Submit button inside the invite modal.
    send_buttons: tuple[str, ...] = (
        "div[role='dialog'] button:has-text('Send invitations')",
        "div[role='dialog'] button:has-text('Send invitation')",
        "div[role='dialog'] button:has-text('Send invite')",
        "div[role='dialog'] button:has-text('Send')",
        "div[role='dialog'] button:has-text('إرسال الدعوة')",
        "div[role='dialog'] button:has-text('إرسال')",
        "div[role='dialog'] button[type='submit']",
    )


DEFAULT_UI_SELECTORS = CanvaUiSelectors()
