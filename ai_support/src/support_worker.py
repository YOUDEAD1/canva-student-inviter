from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence

from telethon import TelegramClient, events
from telethon.errors import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    FloodWaitError,
    SessionExpiredError,
    SessionRevokedError,
)
from telethon.sessions import StringSession
from telethon.tl.types import User

from .ai_client import (
    SAFE_PUBLIC_HANDLES,
    AIClient,
    AIClientError,
    redact_customer_reply,
    redact_sensitive_text,
)
from .config import AppConfig
from .premium_emojis import parse_telegram_markdown, verify_and_apply_premium_emojis
from .storage import CustomerState, SupportStorage

logger = logging.getLogger(__name__)
_SYSTEM_SERVICE_IDS = frozenset({777000, 42777})

NotifyCallback = Callable[[str], Awaitable[None]]
EscalateCallback = Callable[[CustomerState, str, str], Awaitable[None]]


class SessionInvalidError(RuntimeError):
    """Raised when the provided Telethon session is not authorized."""


def _normalize_search_text(text: str) -> str:
    """Fold styled Unicode fonts, Arabic variants, diacritics, and case for search matching."""
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
    folded = (
        no_marks.replace("\u200f", "")
        .replace("\u200e", "")
        .replace("\u200d", "")
        .replace("\u0623", "\u0627")
        .replace("\u0625", "\u0627")
        .replace("\u0622", "\u0627")
        .replace("\u0649", "\u064a")
        .replace("\u0629", "\u0647")
    )
    return " ".join(folded.casefold().split())


_SAVED_NOISE_CMD_RX = re.compile(
    r"^(?:tg://\S+|https?://\S+|t\.me/\S+|@[A-Za-z0-9_]{3,}|\?+)$|"
    r"^\s*(?:امسح|احذف|شيل|اختبر|جرب|اعطيني|عطني|ارسلي|ارسل\s+لي|delete|remove|test)\b",
    re.IGNORECASE,
)
_SAVED_RULE_PREFIX_RX = re.compile(
    r"^(?:/rule\b|/learn\b|#rule\b|#قاعد[ةه]\b|"
    r"(?:قاعد[ةه]|تعليمات|تعليم[ةه]|سياس[ةه]|احفظ|تذكر)\s*[:：\-]?)\s+\S+",
    re.IGNORECASE,
)
_SAVED_SUPPLIER_ASSIGN_RX = re.compile(
    r"(?=.*(?:مزود|مزوّد|مورد|supplier))(?=.*@[A-Za-z0-9_]{4,})",
    re.IGNORECASE,
)


def _is_actionable_saved_instruction(text: str) -> bool:
    """Only save explicit rule/supplier instructions in Saved Messages, ignoring notes/links/tests."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) < 10 or _SAVED_NOISE_CMD_RX.search(cleaned):
        return False
    no_urls = re.sub(r"(?:https?://|tg://|t\.me/)\S+", "", cleaned, flags=re.IGNORECASE).strip()
    if len(no_urls) < 10 or len(no_urls.split()) < 3:
        return False
    if _SAVED_RULE_PREFIX_RX.search(cleaned):
        return True
    if _SAVED_SUPPLIER_ASSIGN_RX.search(cleaned):
        return True
    return False


class SessionDuplicatedError(SessionInvalidError):
    """Raised when Telegram permanently revokes a session used from two IPs at once."""


class _TelethonSessionErrorHandler(logging.Handler):
    """Captures fatal session revocation warnings emitted asynchronously inside Telethon's update loop."""

    def __init__(self, worker: "SupportWorker") -> None:
        super().__init__(level=logging.WARNING)
        self._worker = worker

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc_val = record.exc_info[1] if record.exc_info else None
            msg = record.getMessage()
            is_dup = isinstance(exc_val, AuthKeyDuplicatedError) or (
                "AuthKeyDuplicatedError" in msg
                or "two different IP addresses simultaneously" in msg
            )
            is_revoked = is_dup or isinstance(
                exc_val,
                (AuthKeyUnregisteredError, SessionExpiredError, SessionRevokedError),
            ) or any(
                tok in msg
                for tok in (
                    "AuthKeyUnregisteredError",
                    "SessionExpiredError",
                    "SessionRevokedError",
                )
            )
            if is_revoked:
                self._worker._record_background_session_revocation(msg, is_duplicated=is_dup)
        except Exception:
            pass


class SupportWorker:
    """Runs the dedicated Telegram user account that reads customer DMs, syncs history, and replies with AI."""

    def __init__(
        self,
        config: AppConfig,
        storage: SupportStorage,
        ai_client: AIClient,
        on_notify_admin: NotifyCallback,
        on_escalate: EscalateCallback,
    ) -> None:
        self._config = config
        self._storage = storage
        self._ai = ai_client
        self._on_notify_admin = on_notify_admin
        self._on_escalate = on_escalate

        self._client: Optional[TelegramClient] = None
        self._self_id: Optional[int] = None
        self._account_label: str = ""
        self._pending_tasks: dict[int, asyncio.Task[None]] = {}
        self._pending_images: dict[int, tuple[str, str]] = {}
        self._recent_customer_media: dict[int, list[dict[str, Any]]] = {}
        self._human_cooldown_until: dict[int, float] = {}
        self._ai_sending_chats: dict[int, int] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._running = False
        self._bot_credit_notify_cb = None
        self._on_session_invalidated = None
        self._session_revoked_reason: str = ""
        self._session_revoked_is_duplicated: bool = False
        self._telethon_log_handler: Optional[_TelethonSessionErrorHandler] = None
        self._ui_emoji_map: dict[str, int] = {}
        self._brand_emoji_map: dict[str, int] = {}
        self._emoji_visual_cache: dict[tuple[int, str], dict[str, Any]] = {}
        self._ai.set_telegram_search_callback(self.search_telegram_messages)
        self._ai.set_learn_knowledge_callback(self._save_verified_learning)
        self._ai.set_send_peer_callback(self._send_peer_from_tool)
        self._ai.set_bot_notify_callback(self._dispatch_bot_credit_notice)

    def set_bot_credit_notify_callback(self, cb) -> None:
        self._bot_credit_notify_cb = cb

    def set_session_invalidated_callback(
        self, cb: Optional[Callable[[str, bool], Awaitable[None]]]
    ) -> None:
        self._on_session_invalidated = cb

    def _record_background_session_revocation(self, reason: str, *, is_duplicated: bool) -> None:
        if not self._session_revoked_reason:
            self._session_revoked_reason = str(reason or "Session revoked")[:400]
            self._session_revoked_is_duplicated = bool(is_duplicated)

    def consume_revoked_error(self) -> Optional[tuple[str, bool]]:
        if not self._session_revoked_reason:
            return None
        info = (self._session_revoked_reason, self._session_revoked_is_duplicated)
        self._session_revoked_reason = ""
        self._session_revoked_is_duplicated = False
        return info

    @staticmethod
    async def _safe_disconnect(client: Optional[TelegramClient]) -> None:
        if client is None:
            return
        try:
            await asyncio.wait_for(client.disconnect(), timeout=8.0)
        except Exception:
            pass

    def _attach_telethon_log_handler(self) -> None:
        self._detach_telethon_log_handler()
        handler = _TelethonSessionErrorHandler(self)
        logging.getLogger("telethon").addHandler(handler)
        self._telethon_log_handler = handler

    def _detach_telethon_log_handler(self) -> None:
        if self._telethon_log_handler is not None:
            try:
                logging.getLogger("telethon").removeHandler(self._telethon_log_handler)
            except Exception:
                pass
            self._telethon_log_handler = None

    async def _handle_fatal_session_error(
        self, exc: BaseException, *, is_duplicated: Optional[bool] = None
    ) -> None:
        dup = (
            bool(is_duplicated)
            if is_duplicated is not None
            else isinstance(exc, AuthKeyDuplicatedError)
            or "two different IP addresses simultaneously" in str(exc)
        )
        reason = str(exc or ("AuthKeyDuplicatedError" if dup else "SessionInvalidError"))[:400]
        logger.error("Support session became invalid (duplicated=%s): %s", dup, reason)
        await self.stop()
        if self._on_session_invalidated is not None:
            try:
                await self._on_session_invalidated(reason, dup)
                return
            except Exception as cb_exc:
                logger.warning("Session invalidation callback failed: %s", cb_exc)
        if dup:
            await self._on_notify_admin(
                "🚨 تم إيقاف سيشن حساب الدعم نهائياً بسبب الاتصال من IP مزدوج في نفس الوقت (AuthKeyDuplicatedError)!\n"
                "لا يمكن إعادة استخدام السيشن القديم. استخرج StringSession جديداً وأرسله عبر `/set_session`."
            )
        else:
            await self._on_notify_admin(
                "🚨 انتهت صلاحية سيشن حساب الدعم الفني أو تم تسجيل الخروج!\n"
                "استخدم `/set_session` أو `/login` لإعادة ربط الحساب."
            )

    def set_premium_emoji_catalog(self, ui_map: dict[str, int], brand_map: dict[str, int]) -> None:
        self._ui_emoji_map = dict(ui_map or {})
        self._brand_emoji_map = dict(brand_map or {})

    async def _send_text_message(
        self,
        target: Any,
        text: str,
        *,
        allow_brand_prefix: bool = True,
    ) -> Any:
        clean_text, md_entities = parse_telegram_markdown(text)
        rendered_text = clean_text
        entities: Optional[list[Any]] = md_entities or None
        if self._ui_emoji_map or self._brand_emoji_map:
            rendered_text, entities = await verify_and_apply_premium_emojis(
                self._client,
                self._ai,
                clean_text,
                self._ui_emoji_map,
                self._brand_emoji_map,
                db=getattr(self._storage, "_mongo_db", None),
                visual_cache=self._emoji_visual_cache,
                allow_brand_prefix=allow_brand_prefix,
                base_entities=md_entities,
            )
        if entities:
            try:
                return await self._client.send_message(target, rendered_text, formatting_entities=entities)
            except FloodWaitError:
                raise
            except Exception as exc:
                logger.debug("Premium/entity send fallback (%s): %s", target, exc)
                if md_entities:
                    try:
                        return await self._client.send_message(target, clean_text, formatting_entities=md_entities)
                    except FloodWaitError:
                        raise
                    except Exception:
                        pass
        return await self._client.send_message(target, clean_text)

    async def _dispatch_bot_credit_notice(self, **kwargs) -> None:
        if self._bot_credit_notify_cb is not None:
            await self._bot_credit_notify_cb(**kwargs)

    @staticmethod
    def _classify_visual_proof(msg: Any) -> tuple[bool, str, str]:
        """Identify photos, image files, and short proof videos suitable for forwarding to suppliers."""
        if msg is None:
            return False, "", ""
        if getattr(msg, "photo", None) is not None:
            return True, "jpg", "image/jpeg"
        doc = getattr(msg, "document", None)
        if doc is None:
            return False, "", ""
        mime = str(getattr(doc, "mime_type", "") or "").lower()
        fname = ""
        for attr in getattr(doc, "attributes", []) or []:
            if getattr(attr, "file_name", None):
                fname = str(attr.file_name).lower()
                break
        ext = ""
        if "." in fname:
            ext = fname.rsplit(".", 1)[-1].lower()
        if mime.startswith("image/") or ext in {"jpg", "jpeg", "png", "webp"}:
            out_ext = ext if ext in {"jpg", "jpeg", "png", "webp"} else (mime.split("/", 1)[-1] if "/" in mime else "jpg")
            if out_ext == "jpeg":
                out_ext = "jpg"
            return True, out_ext, mime or "image/jpeg"
        if mime.startswith("video/") or getattr(msg, "video", None) is not None or ext in {"mp4", "mov", "m4v"}:
            out_ext = ext if ext in {"mp4", "mov", "m4v"} else "mp4"
            return True, out_ext, mime or "video/mp4"
        return False, "", ""

    @staticmethod
    def _classify_audio_message(msg: Any) -> tuple[bool, str]:
        """Detect Telegram voice notes or audio files so Gemini can hear them directly."""
        if msg is None:
            return False, ""
        if getattr(msg, "voice", None) is not None:
            return True, "audio/ogg"
        if getattr(msg, "audio", None) is not None:
            doc = getattr(msg, "document", None) or getattr(msg, "audio", None)
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            return True, mime if mime.startswith("audio/") else "audio/mpeg"
        doc = getattr(msg, "document", None)
        if doc is not None:
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            if mime.startswith("audio/"):
                return True, mime
        return False, ""

    @staticmethod
    def _has_deposit_keywords(text: str) -> bool:
        t = (text or "").lower()
        return bool(
            re.search(
                r"(?:txid|tx\s*id|hash|trc20|bep20|erc20|usdt|binance|bybit|toncoin|\bton\b|\bltc\b|"
                r"تحويل|حول[تـ]|إيداع|ايداع|شحن\s*رصيد|رصيدي?\s*(?:ما\s*وصل|لم\s*يصل)|محفظة|ايصال\s*تحويل|wallet\s*transfer|deposit)",
                t,
            )
        )

    def _record_customer_media_cache(
        self,
        user_id: int,
        msg_id: Optional[int],
        raw_bytes: bytes,
        ext: str,
        mime: str,
        ts: Optional[datetime] = None,
    ) -> None:
        if not raw_bytes or len(raw_bytes) > 20 * 1024 * 1024:
            return
        now = datetime.now(timezone.utc)
        dt = ts if ts is not None else now
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(hours=48)
        bucket = [
            item for item in self._recent_customer_media.get(int(user_id), [])
            if isinstance(item.get("ts"), datetime) and item["ts"] >= cutoff
        ]
        if msg_id is not None:
            bucket = [item for item in bucket if item.get("msg_id") != int(msg_id)]
        bucket.append(
            {
                "msg_id": int(msg_id) if msg_id is not None else None,
                "raw": bytes(raw_bytes),
                "ext": ext or "jpg",
                "mime": mime or "image/jpeg",
                "ts": dt,
            }
        )
        self._recent_customer_media[int(user_id)] = bucket[-8:]

    async def _collect_customer_proof_files(
        self,
        customer_user_id: int,
        proof_msg_ids: Sequence[int] = (),
        max_files: int = 6,
        since_hours: float = 48.0,
    ) -> tuple[list[io.BytesIO], list[int]]:
        """Gather recent proof images/videos sent by the customer cleanly without exposing customer forward tags."""
        if not customer_user_id or int(customer_user_id) <= 0:
            return [], []
        uid = int(customer_user_id)
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=since_hours)
        explicit_ids = {int(x) for x in proof_msg_ids if str(x).isdigit()}

        cached = {
            int(item["msg_id"]): item
            for item in self._recent_customer_media.get(uid, [])
            if item.get("msg_id") and isinstance(item.get("raw"), (bytes, bytearray))
        }
        collected: list[tuple[Optional[int], bytes, str, datetime]] = []

        if self._client is not None and hasattr(self._client, "iter_messages"):
            peer: Any = uid
            try:
                await self._client.get_input_entity(peer)
            except Exception:
                cust = self._storage.get_customer(uid)
                if cust and cust.username:
                    peer = cust.username.strip().lstrip("@")
            try:
                async for m in self._client.iter_messages(peer, limit=35):
                    if m is None or getattr(m, "out", False):
                        continue
                    mid = getattr(m, "id", None)
                    m_dt = getattr(m, "date", None)
                    if isinstance(m_dt, datetime):
                        if m_dt.tzinfo is None:
                            m_dt = m_dt.replace(tzinfo=timezone.utc)
                    else:
                        m_dt = now
                    is_explicit = mid is not None and int(mid) in explicit_ids
                    if m_dt < cutoff and not is_explicit:
                        if not explicit_ids:
                            break
                        continue
                    is_proof, ext, mime = self._classify_visual_proof(m)
                    if not is_proof:
                        continue
                    raw: Optional[bytes] = None
                    if mid is not None and int(mid) in cached:
                        c_item = cached[int(mid)]
                        raw = bytes(c_item["raw"])
                        ext = str(c_item.get("ext") or ext)
                    elif hasattr(m, "download_media"):
                        try:
                            dl = await m.download_media(bytes)
                            if isinstance(dl, (bytes, bytearray)) and 0 < len(dl) <= 20 * 1024 * 1024:
                                raw = bytes(dl)
                                self._record_customer_media_cache(uid, mid, raw, ext, mime, ts=m_dt)
                        except Exception as exc:
                            logger.warning("Failed downloading customer proof media (%s/%s): %s", uid, mid, exc)
                    if raw:
                        collected.append((int(mid) if mid is not None else None, raw, ext, m_dt))
                    if len(collected) >= max_files:
                        break
            except Exception as exc:
                logger.warning("Failed scanning live proof media for %s: %s", uid, exc)

        if not collected:
            for item in sorted(
                self._recent_customer_media.get(uid, []),
                key=lambda x: x.get("ts") or now,
            )[-max_files:]:
                raw_b = item.get("raw")
                if isinstance(raw_b, (bytes, bytearray)) and raw_b:
                    dt_i = item["ts"] if isinstance(item.get("ts"), datetime) else now
                    mid_i = int(item["msg_id"]) if item.get("msg_id") is not None else None
                    collected.append((mid_i, bytes(raw_b), str(item.get("ext") or "jpg"), dt_i))

        # Order chronologically (oldest -> newest)
        collected.sort(key=lambda tup: (tup[3], tup[0] or 0))
        collected = collected[-max_files:]
        files: list[io.BytesIO] = []
        used_ids: list[int] = []
        for idx, (mid, raw_b, ext, _) in enumerate(collected, start=1):
            bio = io.BytesIO(raw_b)
            bio.name = f"proof_{idx}.{ext}"
            files.append(bio)
            if mid is not None:
                used_ids.append(mid)
        return files, used_ids

    async def _send_peer_from_tool(
        self,
        target_uid: int = 0,
        username: str = "",
        text: str = "",
        record_as_ai: bool = True,
        admin_notice: str = "",
        proof_from_user_id: int = 0,
        proof_msg_ids: Sequence[int] = (),
    ) -> dict[str, Any]:
        if not text:
            return {"ok": False, "proofs_sent": 0}
        sent_ok = False
        meta: dict[str, Any] = {"proofs_sent": 0}
        try:
            await self.send_manual_reply(
                target_uid,
                text,
                username=username,
                mark_as_ai=record_as_ai,
                proof_from_user_id=proof_from_user_id,
                proof_msg_ids=proof_msg_ids,
                meta_out=meta,
            )
            sent_ok = True
        except Exception as exc:
            logger.warning("Failed direct peer send (%s / %s): %s", target_uid, username, exc)
        proofs_cnt = int(meta.get("proofs_sent") or 0)
        if sent_ok and admin_notice:
            notice = admin_notice
            if proofs_cnt > 0:
                notice += f"\n📸 تم إرفاق <b>{proofs_cnt}</b> صورة/ملف دليل من العميل"
            try:
                await self._on_notify_admin(notice)
            except Exception:
                pass
        return {"ok": sent_ok, "proofs_sent": proofs_cnt}

    async def _save_verified_learning(self, lesson: str, category: str = "ai_updates") -> dict:
        entry = self._storage.upsert_evolved_lesson(
            lesson, category=category, scope="public", source="support_web"
        )
        return entry or {}

    @property
    def is_connected(self) -> bool:
        return bool(
            self._running
            and not self._session_revoked_reason
            and self._client is not None
            and self._client.is_connected()
        )

    @property
    def account_label(self) -> str:
        return self._account_label

    def _raise_if_revoked(self) -> None:
        if self._session_revoked_reason:
            reason = self._session_revoked_reason
            is_dup = self._session_revoked_is_duplicated
            self._session_revoked_reason = ""
            self._session_revoked_is_duplicated = False
            if is_dup:
                raise SessionDuplicatedError(reason)
            raise SessionInvalidError(reason)

    async def start(self, session_string: str) -> str:
        """Connect with the given StringSession, verify authorization, and start listening."""
        await self.stop()
        self._session_revoked_reason = ""
        self._session_revoked_is_duplicated = False

        cleaned = "".join(session_string.replace("\u2014", "--").replace("\u2013", "--").split())
        if not cleaned:
            raise SessionInvalidError("Empty session string")
        if not cleaned.isascii():
            raise SessionInvalidError("Session string contains non-ASCII characters; please copy the raw ASCII StringSession.")

        try:
            session_obj = StringSession(cleaned)
        except Exception as exc:
            raise SessionInvalidError(f"Invalid StringSession format: {exc}") from exc

        client = TelegramClient(
            session_obj,
            self._config.tg_api_id,
            self._config.tg_api_hash,
        )
        self._attach_telethon_log_handler()
        try:
            await client.connect()
            self._raise_if_revoked()

            if not await client.is_user_authorized():
                raise SessionInvalidError("Session is not authorized or has expired")

            me = await client.get_me()
            if not isinstance(me, User):
                raise SessionInvalidError("Session does not belong to a Telegram user account")

            self._self_id = me.id
            full_name = " ".join(part for part in (me.first_name, me.last_name) if part).strip()
            username = f"@{me.username}" if me.username else "no-username"
            self._account_label = f"{full_name} ({username}, id={me.id})"
            self._client = client
            self._running = True

            client.add_event_handler(
                self._handle_incoming_message,
                events.NewMessage(incoming=True, func=lambda e: e.is_private),
            )
            client.add_event_handler(
                self._handle_outgoing_message,
                events.NewMessage(outgoing=True, func=lambda e: e.is_private),
            )
            # Warm Telethon entity cache for recent dialogs
            try:
                await client.get_dialogs(limit=100)
            except AuthKeyDuplicatedError as dup_exc:
                raise SessionDuplicatedError(str(dup_exc)) from dup_exc
            except (AuthKeyUnregisteredError, SessionExpiredError, SessionRevokedError) as rev_exc:
                raise SessionInvalidError(str(rev_exc)) from rev_exc
            except Exception:
                pass
            if self._session_revoked_reason:
                self._client = None
                self._running = False
                self._self_id = None
                self._account_label = ""
                self._raise_if_revoked()
            logger.info("SupportWorker started as %s", self._account_label)
            return self._account_label
        except AuthKeyDuplicatedError as exc:
            self._detach_telethon_log_handler()
            await self._safe_disconnect(client)
            raise SessionDuplicatedError(str(exc)) from exc
        except (AuthKeyUnregisteredError, SessionExpiredError, SessionRevokedError) as exc:
            self._detach_telethon_log_handler()
            await self._safe_disconnect(client)
            raise SessionInvalidError(str(exc)) from exc
        except SessionInvalidError:
            self._detach_telethon_log_handler()
            await self._safe_disconnect(client)
            raise
        except Exception:
            self._detach_telethon_log_handler()
            await self._safe_disconnect(client)
            self._raise_if_revoked()
            raise

    async def stop(self) -> None:
        self._running = False
        self._detach_telethon_log_handler()
        for task in list(self._pending_tasks.values()):
            task.cancel()
        self._pending_tasks.clear()

        if self._client is not None:
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=8.0)
            except Exception as exc:
                logger.warning("Error disconnecting support client: %s", exc)
            self._client = None
        self._self_id = None
        self._account_label = ""

    async def sync_account_history(
        self,
        analyze_style: bool = True,
        reply_unanswered: bool = True,
        max_backlog_days: int = 3,
        max_backlog_replies: int = 10,
        anti_spam_delay_seconds: float = 8.0,
    ) -> dict[str, int]:
        """Read existing private dialogs, learn support style, and reply once to recent (<= 3 days) unanswered chats."""
        if not self.is_connected or self._client is None:
            raise RuntimeError("Support account is not connected")

        dialogs_synced = 0
        messages_imported = 0
        unanswered_recent: list[tuple[int, str]] = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_backlog_days)
        scan_cap = max(self._config.sync_max_dialogs * 5, 350)

        async for dialog in self._client.iter_dialogs(limit=scan_cap):
            entity = dialog.entity
            if not isinstance(entity, User) or entity.bot or entity.id == self._self_id or entity.id in _SYSTEM_SERVICE_IDS:
                continue
            is_unread = int(getattr(dialog, "unread_count", 0) or 0) > 0
            if dialogs_synced >= self._config.sync_max_dialogs and not is_unread:
                continue
            if dialogs_synced >= self._config.sync_max_dialogs + 30:
                break

            full_name = " ".join(
                part for part in (entity.first_name, entity.last_name) if part
            ).strip()
            customer = self._storage.upsert_customer(entity.id, entity.username or "", full_name)
            dialogs_synced += 1

            history_msgs = []
            async for msg in self._client.iter_messages(
                entity, limit=self._config.sync_messages_per_dialog
            ):
                if msg is None:
                    continue
                if msg.document:
                    await self._maybe_index_document(
                        msg, entity.id, entity.username or "", full_name
                    )
                text = (msg.message or "").strip()
                if not text:
                    continue
                role = "assistant" if msg.out else "user"
                msg_dt = msg.date
                if msg_dt is not None and msg_dt.tzinfo is None:
                    msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                ts = msg_dt.isoformat() if msg_dt else None
                history_msgs.append((msg.id, role, text, ts, msg_dt))

            for msg_id, role, text, ts, _ in reversed(history_msgs):
                if self._storage.add_message(
                    entity.id, role, text, tg_msg_id=msg_id, created_at=ts
                ):
                    messages_imported += 1

            if history_msgs and not customer.paused:
                _, last_role, last_text, _, last_dt = history_msgs[0]
                if last_role == "user" and last_dt is not None and last_dt >= cutoff:
                    unanswered_recent.append((entity.id, last_text))

        if analyze_style:
            examples = self._storage.get_recent_support_examples(limit=12)
            if examples:
                try:
                    style_summary = await self._ai.summarize_support_style(
                        examples, admin_rules=self._storage.get_admin_ai_rules()
                    )
                    if style_summary:
                        self._storage.set_learned_style(style_summary)
                except AIClientError as exc:
                    logger.warning("Style analysis skipped due to AI error: %s", exc)

        backlog_replied = 0
        if reply_unanswered and self._storage.is_global_ai_enabled():
            for uid, latest_text in unanswered_recent[:max_backlog_replies]:
                if not self.is_connected:
                    break
                lock = self._user_locks.setdefault(uid, asyncio.Lock())
                async with lock:
                    await self._process_reply(uid, latest_text)
                backlog_replied += 1
                if backlog_replied < min(len(unanswered_recent), max_backlog_replies):
                    await asyncio.sleep(anti_spam_delay_seconds)

        return {
            "dialogs_synced": dialogs_synced,
            "messages_imported": messages_imported,
            "backlog_replied": backlog_replied,
        }

    async def _maybe_index_document(
        self, msg: Any, chat_id: int, username: str = "", full_name: str = ""
    ) -> str:
        """Download and index a small text/csv/log/json document from Telegram into storage."""
        if msg is None or not getattr(msg, "document", None):
            return ""
        try:
            doc = msg.document
            fname = ""
            for attr in getattr(doc, "attributes", []) or []:
                if hasattr(attr, "file_name") and attr.file_name:
                    fname = str(attr.file_name)
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            is_text_ext = fname.lower().endswith((".txt", ".csv", ".log", ".json"))
            if not (is_text_ext or mime.startswith("text/")):
                return ""
            if getattr(doc, "size", 0) > 512 * 1024:
                return ""
            if getattr(msg, "id", None) and self._storage.has_indexed_supplier_file(chat_id, int(msg.id)):
                return ""
            raw_txt = await msg.download_media(bytes)
            if not isinstance(raw_txt, (bytes, bytearray)):
                return ""
            decoded = bytes(raw_txt).decode("utf-8", errors="replace")
            self._storage.index_supplier_file(
                chat_id=chat_id,
                username=username,
                name=full_name or str(chat_id),
                file_name=fname or "supplier.txt",
                content=decoded,
                tg_msg_id=msg.id,
            )
            return decoded
        except Exception as exc:
            logger.warning("Failed to index document from %s: %s", chat_id, exc)
            return ""

    async def search_telegram_messages(self, query: str, limit: int = 10) -> list[dict]:
        """Search globally across all 1000+ Telegram dialogs or fetch files from a specific chat."""
        if not self.is_connected or self._client is None:
            return []
        cleaned = query.strip()
        if not cleaned:
            return []

        if cleaned.startswith("__FETCH_CHAT__:"):
            target_raw = cleaned[len("__FETCH_CHAT__:") :].strip()
            target: int | str = int(target_raw) if target_raw.lstrip("-").isdigit() else target_raw.lstrip("@")
            results: list[dict] = []
            try:
                entity = await self._client.get_entity(target)
                cid = int(getattr(entity, "id", 0) or (target if isinstance(target, int) else 0))
                uname = getattr(entity, "username", "") or ""
                title = (
                    getattr(entity, "title", None)
                    or " ".join(
                        p for p in (getattr(entity, "first_name", ""), getattr(entity, "last_name", "")) if p
                    ).strip()
                )
                async for msg in self._client.iter_messages(entity, limit=40):
                    if msg is None:
                        continue
                    file_content = ""
                    file_name = ""
                    if msg.document:
                        file_content = await self._maybe_index_document(msg, cid, uname, title)
                        for attr in getattr(msg.document, "attributes", []) or []:
                            if hasattr(attr, "file_name") and attr.file_name:
                                file_name = str(attr.file_name)
                    mdt = msg.date
                    if mdt is not None and mdt.tzinfo is None:
                        mdt = mdt.replace(tzinfo=timezone.utc)
                    m_iso = mdt.isoformat() if mdt else ""
                    if file_content:
                        lines = [ln for ln in file_content.splitlines() if ln.strip()]
                        results.append(
                            {
                                "type": "file",
                                "chat_id": cid,
                                "username": f"@{uname}" if uname else "",
                                "file_name": file_name or "file.txt",
                                "line_count": len(lines),
                                "content": file_content[:8000],
                                "date": m_iso,
                            }
                        )
                    elif msg.message or msg.media:
                        m_body = (msg.message or "").strip() or ("[Customer sent media/attachment]" if not msg.out else "[Support sent media/attachment]")
                        is_owner = bool(msg.out) and self._storage.is_human_owner_msg(cid, getattr(msg, "id", None))
                        skind = ("owner" if is_owner else "ai") if msg.out else "customer"
                        speaker = ("المالك البشري" if is_owner else "الدعم الذكي") if msg.out else "العميل"
                        self._storage.add_message(
                            cid,
                            "assistant" if msg.out else "user",
                            m_body,
                            tg_msg_id=msg.id,
                            created_at=m_iso or None,
                            sender_kind=skind,
                        )
                        results.append(
                            {
                                "type": "message",
                                "chat_id": cid,
                                "username": f"@{uname}" if uname else "",
                                "name": title,
                                "outgoing": bool(msg.out),
                                "sender_kind": skind,
                                "speaker": speaker,
                                "date": m_iso,
                                "text": m_body[:1200],
                            }
                        )
            except Exception as exc:
                results.append({"type": "error", "error": str(exc)})
            return results

        results: list[dict] = []
        seen_chat_ids: set[int] = set()
        q_norm = _normalize_search_text(cleaned.lstrip("@"))
        q_tokens = [t for t in re.split(r"[\s_\-]+", q_norm) if t]

        # Phase A: Scan private user dialogs by display name (with/without @username), @username, or ID
        if q_norm:
            try:
                async for dialog in self._client.iter_dialogs(limit=500):
                    entity = dialog.entity
                    if not isinstance(entity, User) or entity.bot or entity.id == self._self_id or entity.id in _SYSTEM_SERVICE_IDS:
                        continue
                    cid = int(entity.id)
                    uname = getattr(entity, "username", "") or ""
                    full_name = " ".join(
                        p for p in (getattr(entity, "first_name", ""), getattr(entity, "last_name", "")) if p
                    ).strip()
                    hay = _normalize_search_text(f"{full_name} {uname} {cid}")
                    matched = (q_norm in hay) or (bool(q_tokens) and all(tok in hay for tok in q_tokens))
                    if not matched:
                        continue

                    seen_chat_ids.add(cid)
                    self._storage.upsert_customer(cid, uname, full_name)
                    recent_msgs: list[dict[str, Any]] = []
                    latest_text = ""
                    latest_date = ""
                    imported_pairs: list[tuple[int, str, str, Optional[str]]] = []
                    async for m in self._client.iter_messages(entity, limit=6):
                        if m is None:
                            continue
                        if m.document:
                            await self._maybe_index_document(m, cid, uname, full_name)
                        mtxt = (m.message or "").strip()
                        if not mtxt and m.media:
                            mtxt = "[Customer sent media/attachment]" if not m.out else "[Support sent media/attachment]"
                        mdt = m.date
                        if mdt is not None and mdt.tzinfo is None:
                            mdt = mdt.replace(tzinfo=timezone.utc)
                        mts = mdt.isoformat() if mdt else None
                        role = "assistant" if m.out else "user"
                        if mtxt:
                            imported_pairs.append((m.id, role, mtxt, mts))
                            recent_msgs.append(
                                {
                                    "role": role,
                                    "outgoing": bool(m.out),
                                    "date": mts or "",
                                    "text": mtxt[:300],
                                }
                            )
                            if not latest_text:
                                latest_text = mtxt[:400]
                                latest_date = mts or ""
                    for mid, role, mtxt, mts in reversed(imported_pairs):
                        self._storage.add_message(cid, role, mtxt, tg_msg_id=mid, created_at=mts)
                    recent_msgs.reverse()
                    results.append(
                        {
                            "match_type": "dialog_name",
                            "chat_id": cid,
                            "username": f"@{uname}" if uname else "",
                            "has_username": bool(uname),
                            "name": full_name,
                            "unread_count": int(getattr(dialog, "unread_count", 0) or 0),
                            "date": latest_date,
                            "text": latest_text,
                            "recent_messages": recent_msgs,
                        }
                    )
                    if len(results) >= limit:
                        break
            except Exception as exc:
                logger.warning("Dialog scan during search_telegram_messages failed: %s", exc)

        # Phase B: Global message-content search across remaining chats
        if len(results) < limit:
            async for msg in self._client.iter_messages(None, search=cleaned, limit=limit):
                if msg is None:
                    continue
                chat = await msg.get_chat()
                if not isinstance(chat, User) or chat.bot or chat.id == self._self_id:
                    continue
                chat_id = int(getattr(chat, "id", msg.chat_id))
                if chat_id in seen_chat_ids:
                    continue
                seen_chat_ids.add(chat_id)
                username = getattr(chat, "username", "") or ""
                title = " ".join(
                    p for p in (getattr(chat, "first_name", ""), getattr(chat, "last_name", "")) if p
                ).strip()
                self._storage.upsert_customer(chat_id, username, title)
                if msg.document:
                    await self._maybe_index_document(msg, chat_id, username, title)
                results.append(
                    {
                        "match_type": "message_text",
                        "chat_id": chat_id,
                        "username": f"@{username}" if username else "",
                        "has_username": bool(username),
                        "name": title,
                        "outgoing": bool(msg.out),
                        "date": msg.date.isoformat() if msg.date else "",
                        "text": (msg.message or "")[:400],
                    }
                )
                if len(results) >= limit:
                    break
        results.extend(self._storage.search_supplier_files(cleaned, limit=5))
        return results

    async def send_manual_reply(
        self,
        user_id: int,
        text: str,
        username: str = "",
        mark_as_ai: bool = False,
        proof_from_user_id: int = 0,
        proof_msg_ids: Sequence[int] = (),
        meta_out: Optional[dict[str, Any]] = None,
        allow_brand_prefix: Optional[bool] = None,
    ) -> int:
        if not self.is_connected or self._client is None:
            raise RuntimeError("Support account is not connected")
        uname = username.strip().lstrip("@")
        target: int | str = uname if (not user_id or user_id <= 0) and uname else user_id
        resolved_uid = int(user_id) if (user_id and user_id > 0) else 0
        if isinstance(target, int) and target > 0:
            try:
                await self._client.get_input_entity(target)
            except Exception:
                if not uname:
                    cust = self._storage.get_customer(user_id)
                    if cust and cust.username:
                        uname = cust.username.strip().lstrip("@")
                if uname:
                    target = uname
                else:
                    await self._client.get_dialogs(limit=200)
        if resolved_uid <= 0 and isinstance(target, str):
            try:
                ent = await self._client.get_entity(target)
                resolved_uid = int(getattr(ent, "id", 0) or 0)
                if resolved_uid > 0:
                    target = resolved_uid
            except Exception:
                pass

        proof_files: list[io.BytesIO] = []
        if proof_from_user_id and int(proof_from_user_id) > 0:
            try:
                proof_files, _ = await self._collect_customer_proof_files(
                    int(proof_from_user_id), proof_msg_ids=proof_msg_ids
                )
            except Exception as exc:
                logger.warning("Could not gather proof files from %s: %s", proof_from_user_id, exc)
                proof_files = []

        if mark_as_ai and resolved_uid > 0:
            self._ai_sending_chats[resolved_uid] = self._ai_sending_chats.get(resolved_uid, 0) + 1
        try:
            sent_items: list[Any] = []
            proofs_sent = 0
            if proof_files:
                try:
                    file_arg: Any = proof_files if len(proof_files) > 1 else proof_files[0]
                    if len(text) <= 950:
                        res_media = await self._client.send_file(target, file_arg, caption=text)
                        sent_items = list(res_media) if isinstance(res_media, list) else [res_media]
                    else:
                        sent_txt = await self._send_text_message(target, text, allow_brand_prefix=False)
                        sent_items.append(sent_txt)
                        res_media = await self._client.send_file(
                            target, file_arg, caption="📎 Customer proof screenshots attached."
                        )
                        sent_items.extend(list(res_media) if isinstance(res_media, list) else [res_media])
                    proofs_sent = len(proof_files)
                except Exception as exc:
                    logger.warning("send_file proof attachment failed (%s), falling back to text: %s", target, exc)
                    for bio in proof_files:
                        try:
                            bio.seek(0)
                        except Exception:
                            pass
                    sent_items = [await self._send_text_message(target, text, allow_brand_prefix=False)]
            else:
                use_brand = allow_brand_prefix if allow_brand_prefix is not None else (not bool(proof_from_user_id))
                sent_items = [await self._send_text_message(target, text, allow_brand_prefix=use_brand)]

            first_sent = sent_items[0] if sent_items else None
            real_uid = int(getattr(first_sent, "chat_id", None) or resolved_uid or user_id or 0)
            if real_uid <= 0 and isinstance(target, str):
                try:
                    ent = await self._client.get_entity(target)
                    real_uid = int(getattr(ent, "id", 0) or 0)
                except Exception:
                    pass
            if real_uid > 0:
                for sm in sent_items:
                    mid = getattr(sm, "id", None)
                    if mark_as_ai:
                        self._storage.record_ai_sent_id(real_uid, mid)
                log_txt = f"{text}\n[Attached {proofs_sent} proof image(s)]" if proofs_sent > 0 else text
                self._storage.add_message(
                    real_uid, "assistant", log_txt, tg_msg_id=getattr(first_sent, "id", None)
                )
            if meta_out is not None:
                meta_out["proofs_sent"] = proofs_sent
                meta_out["target_uid"] = real_uid
            return real_uid
        finally:
            if mark_as_ai and resolved_uid > 0:
                rem = self._ai_sending_chats.get(resolved_uid, 1) - 1
                if rem <= 0:
                    self._ai_sending_chats.pop(resolved_uid, None)
                else:
                    self._ai_sending_chats[resolved_uid] = rem

    async def _handle_outgoing_message(self, event: events.NewMessage.Event) -> None:
        """Record manual replies typed by the human owner and pause AI for 3 minutes."""
        if not self._running or event.message is None:
            return
        chat_id = event.chat_id
        if not isinstance(chat_id, int) or chat_id <= 0:
            return
        msg_id = getattr(event.message, "id", None)
        if chat_id == self._self_id:
            if self._ai_sending_chats.get(chat_id, 0) > 0 or self._storage.is_ai_sent_id(chat_id, msg_id):
                return
            if getattr(event.message, "fwd_from", None) is not None:
                return
            self_txt = (event.message.message or "").strip()
            if not self_txt or self_txt.startswith(("✅", "⚠️", "[EPHS]")):
                return
            if _is_actionable_saved_instruction(self_txt):
                try:
                    asyncio.create_task(self._handle_owner_saved_instruction(self_txt))
                except RuntimeError:
                    pass
            return
        try:
            chat = await event.get_chat()
            if isinstance(chat, User) and chat.bot:
                return
        except Exception:
            pass
        if self._ai_sending_chats.get(chat_id, 0) > 0:
            self._storage.record_ai_sent_id(chat_id, msg_id)
            return
        if self._storage.is_ai_sent_id(chat_id, msg_id):
            return

        self._storage.record_human_sent_id(chat_id, msg_id)
        self._human_cooldown_until[chat_id] = asyncio.get_running_loop().time() + 180.0
        text = (event.message.message or "").strip()
        if event.message.document:
            await self._maybe_index_document(event.message, chat_id)

        if not text:
            return
        existing = self._pending_tasks.get(chat_id)
        if existing and not existing.done():
            existing.cancel()
        self._storage.add_message(chat_id, "assistant", text, tg_msg_id=msg_id)
        is_sup_chat = chat_id in set(self._storage.get_supplier_user_ids())
        if len(text) >= 6 and text.lower() not in {"ok", "okay", "ty", "hi", "hello", "تمام", "????", "???"}:
            self._storage.append_contact_owner_note(chat_id, text, is_supplier=True if is_sup_chat else None)
            if any(kw in text for kw in ("مزود", "مزوّد", "مورد")) and any(kw in text for kw in ("هذا", "تذكر", "سجل", "احفظ")):
                cust = self._storage.get_customer(chat_id)
                self._storage.register_known_supplier(
                    user_id=chat_id,
                    username=(cust.username if cust else ""),
                    category=text[:120],
                )
        recent = self._storage.get_recent_messages(chat_id, 10)
        last_user_idx = -1
        for i in range(len(recent) - 1, -1, -1):
            if recent[i].role == "user":
                last_user_idx = i
                break
        if last_user_idx >= 0:
            last_user = recent[last_user_idx].content
            trailing_owner = [
                m.content.strip()
                for m in recent[last_user_idx + 1 :]
                if m.role == "assistant" and m.content.strip()
            ]
            combined = " | ".join(trailing_owner) if trailing_owner else text
            if len(combined) >= 8 and combined.lower() not in {"ok", "okay", "ty", "hi", "hello", "تمام"}:
                count = self._storage.record_learning_example(last_user, combined)
                prev_ai = self._storage.get_last_ai_reply(chat_id).strip()
                try:
                    asyncio.create_task(self._evolve_from_owner_bg(last_user, prev_ai, combined))
                except RuntimeError:
                    pass
                if count > 0 and count % 3 == 0:
                    try:
                        asyncio.create_task(self._refresh_learned_style_bg())
                    except RuntimeError:
                        pass

    async def _handle_owner_saved_instruction(self, text: str) -> None:
        """Persist rules/suppliers sent by the owner inside Saved Messages and confirm back."""
        try:
            terms = self._storage.get_confidential_terms()
            dispatched_all: list[str] = []
            for mh in re.finditer(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]{4,})", text):
                h = mh.group(1)
                if h.lower() not in SAFE_PUBLIC_HANDLES and any(k in text for k in ("مزود", "مزوّد", "مورد", "supplier")):
                    d_tks = self._storage.register_known_supplier(username=h, category=text[:140])
                    dispatched_all.extend(d_tks)
            res = await self._ai.distill_evolution_lesson(
                "تعليمات مباشرة من المالك في الشات",
                "",
                text,
                admin_rules=self._storage.get_admin_ai_rules(),
                confidential_terms=terms,
            )
            saved_summary = text[:260]
            if res and res.get("lesson"):
                self._storage.upsert_evolved_lesson(
                    res["lesson"],
                    category=res.get("category", "policy_lesson"),
                    scope=res.get("scope", "public"),
                    source="owner_saved_chat",
                )
                saved_summary = res["lesson"]
            else:
                self._storage.upsert_evolved_lesson(
                    text[:360],
                    category="policy_lesson",
                    scope="admin_only" if any(k in text for k in ("مورد", "مزود", "مزوّد", "@")) else "public",
                    source="owner_saved_chat",
                )
            self._storage.add_admin_ai_rule(saved_summary)
            extra = f"\n📨 تم تحويل التذاكر المعلقة للمزوّد: {', '.join(dispatched_all)}" if dispatched_all else ""
            if self.is_connected and self._self_id:
                await self.send_manual_reply(
                    self._self_id,
                    f"✅ تم حفظ وتثبيت التعليمات في قاعدة البيانات:\n• {saved_summary}{extra}",
                    mark_as_ai=True,
                )
        except Exception as exc:
            logger.warning("Owner saved instruction handling failed: %s", exc)

    async def _evolve_from_owner_bg(self, last_user: str, prev_ai: str, owner_reply: str) -> None:
        try:
            res = await self._ai.distill_evolution_lesson(
                last_user,
                prev_ai,
                owner_reply,
                admin_rules=self._storage.get_admin_ai_rules(),
                confidential_terms=self._storage.get_confidential_terms(),
            )
            if res and res.get("lesson"):
                self._storage.upsert_evolved_lesson(
                    res["lesson"],
                    category=res.get("category", "policy_lesson"),
                    scope=res.get("scope", "public"),
                    source="owner_correction",
                )
        except Exception as exc:
            logger.debug("Background evolution distillation skipped: %s", exc)

    async def _refresh_learned_style_bg(self) -> None:
        try:
            examples = self._storage.get_learning_examples()
            if not examples:
                return
            summary = await self._ai.summarize_support_style(
                examples[-15:], admin_rules=self._storage.get_admin_ai_rules()
            )
            if summary:
                self._storage.set_learned_style(summary)
        except Exception as exc:
            logger.debug("Background style refresh skipped: %s", exc)

    async def _handle_incoming_message(self, event: events.NewMessage.Event) -> None:
        if not self._running or event.message is None:
            return

        sender = await event.get_sender()
        if not isinstance(sender, User):
            return
        if sender.bot or sender.id == self._self_id or sender.id in _SYSTEM_SERVICE_IDS:
            return

        user_id = sender.id
        username = sender.username or ""
        full_name = " ".join(part for part in (sender.first_name, sender.last_name) if part).strip()
        customer = self._storage.upsert_customer(user_id, username, full_name)

        text = (event.message.message or "").strip()
        is_proof_media, p_ext, p_mime = self._classify_visual_proof(event.message)
        is_audio_msg, audio_mime = self._classify_audio_message(event.message)
        deposit_context_now = self._has_deposit_keywords(text) or any(
            self._has_deposit_keywords(m.content) for m in self._storage.get_recent_messages(user_id, 6) if m.role == "user"
        )
        if is_proof_media:
            try:
                raw_bytes = await event.message.download_media(bytes)
                if isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= 20 * 1024 * 1024:
                    raw_b = bytes(raw_bytes)
                    self._record_customer_media_cache(
                        user_id, getattr(event.message, "id", None), raw_b, p_ext, p_mime
                    )
                    if p_mime.startswith("image/") and len(raw_b) <= 4 * 1024 * 1024:
                        b64 = base64.b64encode(raw_b).decode("ascii")
                        self._pending_images[user_id] = (b64, p_mime)
                    self._storage.update_customer_evidence(
                        user_id,
                        wallet_proof_seen=bool(p_mime.startswith("image/") and deposit_context_now),
                        wallet_note=(text[:180] or f"uploaded_{p_ext}") if deposit_context_now else "",
                        proof_msg_id=getattr(event.message, "id", None),
                    )
            except Exception as exc:
                logger.warning("Failed to download incoming proof media from %s: %s", user_id, exc)
        elif is_audio_msg:
            try:
                raw_audio = await event.message.download_media(bytes)
                if isinstance(raw_audio, (bytes, bytearray)) and 0 < len(raw_audio) <= 6 * 1024 * 1024:
                    b64_a = base64.b64encode(bytes(raw_audio)).decode("ascii")
                    self._pending_images[user_id] = (b64_a, audio_mime)
            except Exception as exc:
                logger.warning("Failed to download incoming audio from %s: %s", user_id, exc)

        if text:
            m_tx = re.search(r"\b(?:0x)?[0-9a-fA-F]{64}\b", text)
            m_bot_id = re.search(r"\b(\d{6,15})\b", text)
            if m_tx or ("id" in text.lower() and m_bot_id):
                self._storage.update_customer_evidence(
                    user_id,
                    tx_id=m_tx.group(0) if m_tx else "",
                )

        if event.message.document and not is_proof_media and not is_audio_msg:
            await self._maybe_index_document(event.message, user_id, username, full_name)

        if not text:
            if is_audio_msg:
                text = "[Customer sent a voice/audio message]"
            elif is_proof_media:
                text = "[Customer sent an image/attachment]"
            elif event.message.media:
                text = "[Customer sent an image/attachment]"
            else:
                return

        self._storage.add_message(user_id, "user", text, tg_msg_id=event.message.id)

        if not self._storage.is_global_ai_enabled() or customer.paused:
            return

        cooldown_until = self._human_cooldown_until.get(user_id, 0.0)
        if asyncio.get_running_loop().time() < cooldown_until:
            return

        existing = self._pending_tasks.get(user_id)
        if existing and not existing.done():
            existing.cancel()

        task = asyncio.create_task(self._debounced_reply(user_id, text))
        self._pending_tasks[user_id] = task

    async def _debounced_reply(self, user_id: int, latest_text: str) -> None:
        try:
            if self._config.debounce_seconds > 0:
                await asyncio.sleep(self._config.debounce_seconds)

            lock = self._user_locks.setdefault(user_id, asyncio.Lock())
            async with lock:
                await self._process_reply(user_id, latest_text)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Unexpected error in debounced reply for user %s: %s", user_id, exc)
        finally:
            current = self._pending_tasks.get(user_id)
            if current is asyncio.current_task():
                self._pending_tasks.pop(user_id, None)

    async def _process_reply(self, user_id: int, latest_text: str) -> None:
        if not self.is_connected or self._client is None:
            return
        if not self._storage.is_global_ai_enabled():
            return

        customer = self._storage.get_customer(user_id)
        if customer is None or customer.paused:
            return

        # Fetch live recent messages (up to 40) directly from Telegram so AI sees FULL owner + customer thread
        live_msgs = []
        raw_fetched: list[tuple[int, str, str, str, Optional[int]]] = []
        live_proof_ids: list[int] = []
        has_recent_dep_kw = False
        try:
            now_utc = datetime.now(timezone.utc)
            async for m in self._client.iter_messages(user_id, limit=40):
                if m is None:
                    continue
                is_p, _, _ = self._classify_visual_proof(m)
                is_aud, aud_mime = self._classify_audio_message(m)
                if m.document and not is_p and not is_aud:
                    await self._maybe_index_document(m, user_id, customer.username or "", customer.full_name)
                m_dt = m.date
                if m_dt is not None and m_dt.tzinfo is None:
                    m_dt = m_dt.replace(tzinfo=timezone.utc)
                if not m.out and getattr(m, "id", None):
                    if is_p and (m_dt is None or (now_utc - m_dt) <= timedelta(hours=48)):
                        live_proof_ids.append(int(m.id))
                m_text = (m.message or "").strip()
                if not m.out and m_text and (m_dt is None or (now_utc - m_dt) <= timedelta(hours=48)):
                    if self._has_deposit_keywords(m_text):
                        has_recent_dep_kw = True
                if not m_text:
                    if is_aud:
                        m_text = "[Customer sent a voice/audio message]" if not m.out else "[Sent voice/audio]"
                        if not m.out and user_id not in self._pending_images and hasattr(m, "download_media"):
                            try:
                                raw_a = await m.download_media(bytes)
                                if isinstance(raw_a, (bytes, bytearray)) and 0 < len(raw_a) <= 6 * 1024 * 1024:
                                    self._pending_images[user_id] = (base64.b64encode(bytes(raw_a)).decode("ascii"), aud_mime)
                            except Exception:
                                pass
                    elif m.media:
                        m_text = "[Customer sent an image/attachment]" if not m.out else "[Sent attachment]"
                if not m_text:
                    continue
                m_ts = m_dt.isoformat() if m_dt else ""
                m_role = "assistant" if m.out else "user"
                is_owner = (m_role == "assistant") and self._storage.is_human_owner_msg(user_id, getattr(m, "id", None))
                skind = ("owner" if is_owner else "ai") if m_role == "assistant" else "customer"
                self._storage.add_message(user_id, m_role, m_text, tg_msg_id=m.id, created_at=m_ts, sender_kind=skind)
                if is_owner:
                    m_text = f"[رد المالك البشري — له الأولوية القصوى]: {m_text}"
                mid_i = int(getattr(m, "id", 0) or 0)
                reply_to_id = getattr(m, "reply_to_msg_id", None) or getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
                raw_fetched.append((mid_i, m_role, m_text, m_ts, int(reply_to_id) if reply_to_id else None))
            id_to_text = {mid_i: txt for mid_i, _, txt, _, _ in raw_fetched if mid_i}
            for mid_i, m_role, m_text, m_ts, r_id in raw_fetched:
                if r_id and r_id in id_to_text and r_id != mid_i:
                    quoted = " ".join(id_to_text[r_id].split())[:90]
                    m_text = f'[رداً على رسالة سابقة: "{quoted}"] {m_text}'
                live_msgs.append((m_role, m_text, m_ts))
            for pid in reversed(live_proof_ids):
                self._storage.update_customer_evidence(user_id, wallet_proof_seen=has_recent_dep_kw, proof_msg_id=pid)
        except Exception as exc:
            logger.warning("Live Telegram history fetch failed for %s: %s", user_id, exc)

        if live_msgs:
            from .storage import ChatMessage
            history = [
                ChatMessage(role=r, content=t, created_at=ts)
                for r, t, ts in reversed(live_msgs)
            ]
        else:
            history = self._storage.get_recent_messages(
                user_id, max(20, self._config.max_history_messages)
            )
        if not history or history[-1].role != "user":
            return

        # Keep active conversation thread (break only on >48h time gap)
        session_history = [history[-1]]
        for idx in range(len(history) - 2, -1, -1):
            try:
                t_next = datetime.fromisoformat(session_history[0].created_at.replace("Z", "+00:00"))
                t_prev = datetime.fromisoformat(history[idx].created_at.replace("Z", "+00:00"))
                if (t_next - t_prev) > timedelta(hours=48):
                    break
            except Exception:
                pass
            session_history.insert(0, history[idx])
        history = session_history

        learned_style = self._storage.get_learned_style()
        admin_rules = self._storage.get_admin_ai_rules()
        confidential_terms = self._storage.get_confidential_terms()
        evolved_knowledge = self._storage.get_evolved_knowledge(include_admin_only=True)
        catalog_snapshot = self._storage.get_catalog_snapshot()
        preferred_model = self._storage.get_support_model_pref()
        supplier_ids = set(self._storage.get_supplier_user_ids())
        supplier_handles = {
            h.strip().lstrip("@").lower()
            for h in confidential_terms
            if h.strip() and h.strip().lstrip("@").lower() not in SAFE_PUBLIC_HANDLES
        }
        cust_uname_low = (customer.username or "").strip().lstrip("@").lower()
        is_supplier = (user_id in supplier_ids) or (bool(cust_uname_low) and cust_uname_low in supplier_handles)
        if is_supplier and user_id not in supplier_ids:
            supplier_ids.add(user_id)
            self._storage.set_supplier_user_ids(sorted(supplier_ids))
        complaint_time_iso = ""
        for msg in reversed(history):
            if msg.role == "user":
                complaint_time_iso = msg.created_at
            else:
                break
        image_b64, image_mime = self._pending_images.pop(user_id, ("", "image/jpeg"))
        try:
            ai_reply = await self._ai.generate_reply(
                customer.full_name,
                history,
                learned_style=learned_style,
                admin_rules=admin_rules,
                customer_user_id=user_id,
                complaint_time_iso=complaint_time_iso,
                image_b64=image_b64,
                image_mime=image_mime,
                is_supplier=is_supplier,
                confidential_terms=confidential_terms,
                customer_username=customer.username or "",
                evolved_knowledge=evolved_knowledge,
                catalog_snapshot=catalog_snapshot,
                preferred_model=preferred_model,
            )
        except AIClientError as exc:
            logger.error("AI generation failed for user %s: %s", user_id, exc)
            await self._on_notify_admin(
                f"⚠️ تعذر توليد رد الذكاء الاصطناعي للعميل `{user_id}`:\n`{exc}`"
            )
            return

        if not self.is_connected or self._client is None:
            return

        try:
            if getattr(ai_reply, "skip", False):
                return

            if self._config.typing_delay_seconds > 0:
                async with self._client.action(user_id, "typing"):
                    await asyncio.sleep(self._config.typing_delay_seconds)

            safe_text = redact_customer_reply(
                ai_reply.text,
                extra_secrets=(
                    self._config.tg_bot_token,
                    self._config.mongo_uri,
                    self._config.session_encryption_key,
                    self._storage.get_support_session(),
                ),
                confidential_terms=confidential_terms,
                is_supplier=is_supplier,
                allowed_username=customer.username or "",
            )
            self._ai_sending_chats[user_id] = self._ai_sending_chats.get(user_id, 0) + 1
            try:
                sent = await self._send_text_message(
                    user_id,
                    safe_text,
                    allow_brand_prefix=not is_supplier,
                )
                self._storage.record_ai_sent_id(user_id, getattr(sent, "id", None))
                self._storage.add_message(
                    user_id, "assistant", safe_text, tg_msg_id=sent.id
                )
            finally:
                rem = self._ai_sending_chats.get(user_id, 1) - 1
                if rem <= 0:
                    self._ai_sending_chats.pop(user_id, None)
                else:
                    self._ai_sending_chats[user_id] = rem

            if ai_reply.escalated:
                updated = self._storage.get_customer(user_id) or customer
                await self._on_escalate(updated, latest_text, ai_reply.text)

        except FloodWaitError as exc:
            logger.warning("FloodWait %ss while replying to %s", exc.seconds, user_id)
            await self._on_notify_admin(
                f"⏳ تيليجرام فرض انتظار مؤقت ({exc.seconds} ثانية) على حساب الدعم الفني."
            )
        except (
            AuthKeyDuplicatedError,
            AuthKeyUnregisteredError,
            SessionExpiredError,
            SessionRevokedError,
        ) as exc:
            await self._handle_fatal_session_error(exc)
