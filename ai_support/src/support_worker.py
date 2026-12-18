from __future__ import annotations

import asyncio
import base64
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from telethon import TelegramClient, events
from telethon.errors import (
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
from .storage import CustomerState, SupportStorage

logger = logging.getLogger(__name__)

NotifyCallback = Callable[[str], Awaitable[None]]
EscalateCallback = Callable[[CustomerState, str, str], Awaitable[None]]


class SessionInvalidError(RuntimeError):
    """Raised when the provided Telethon session is not authorized."""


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
        self._human_cooldown_until: dict[int, float] = {}
        self._ai_sending_chats: dict[int, int] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._running = False
        self._bot_credit_notify_cb = None
        self._ai.set_telegram_search_callback(self.search_telegram_messages)
        self._ai.set_learn_knowledge_callback(self._save_verified_learning)
        self._ai.set_send_peer_callback(self._send_peer_from_tool)
        self._ai.set_bot_notify_callback(self._dispatch_bot_credit_notice)

    def set_bot_credit_notify_callback(self, cb) -> None:
        self._bot_credit_notify_cb = cb

    async def _dispatch_bot_credit_notice(self, **kwargs) -> None:
        if self._bot_credit_notify_cb is not None:
            await self._bot_credit_notify_cb(**kwargs)

    async def _send_peer_from_tool(
        self,
        target_uid: int = 0,
        username: str = "",
        text: str = "",
        record_as_ai: bool = True,
        admin_notice: str = "",
    ) -> bool:
        if not text:
            return False
        sent_ok = False
        try:
            await self.send_manual_reply(target_uid, text, username=username, mark_as_ai=record_as_ai)
            sent_ok = True
        except Exception as exc:
            logger.warning("Failed direct peer send (%s / %s): %s", target_uid, username, exc)
        if sent_ok and admin_notice:
            try:
                await self._on_notify_admin(admin_notice)
            except Exception:
                pass
        return sent_ok

    async def _save_verified_learning(self, lesson: str, category: str = "ai_updates") -> dict:
        entry = self._storage.upsert_evolved_lesson(
            lesson, category=category, scope="public", source="support_web"
        )
        return entry or {}

    @property
    def is_connected(self) -> bool:
        return bool(self._running and self._client is not None and self._client.is_connected())

    @property
    def account_label(self) -> str:
        return self._account_label

    async def start(self, session_string: str) -> str:
        """Connect with the given StringSession, verify authorization, and start listening."""
        await self.stop()

        cleaned = "".join(session_string.replace("\u2014", "--").replace("\u2013", "--").split())
        if not cleaned:
            raise SessionInvalidError("Empty session string")
        if not cleaned.isascii():
            raise SessionInvalidError("Session string contains non-ASCII characters; please copy the raw ASCII StringSession.")

        client = TelegramClient(
            StringSession(cleaned),
            self._config.tg_api_id,
            self._config.tg_api_hash,
        )
        await client.connect()
        try:
            if not await client.is_user_authorized():
                await client.disconnect()
                raise SessionInvalidError("Session is not authorized or has expired")

            me = await client.get_me()
            if not isinstance(me, User):
                await client.disconnect()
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
            except Exception:
                pass
            logger.info("SupportWorker started as %s", self._account_label)
            return self._account_label
        except Exception:
            if client.is_connected():
                await client.disconnect()
            raise

    async def stop(self) -> None:
        self._running = False
        for task in list(self._pending_tasks.values()):
            task.cancel()
        self._pending_tasks.clear()

        if self._client is not None:
            try:
                await self._client.disconnect()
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

        async for dialog in self._client.iter_dialogs(limit=self._config.sync_max_dialogs):
            entity = dialog.entity
            if not isinstance(entity, User) or entity.bot or entity.id == self._self_id:
                continue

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
                async for msg in self._client.iter_messages(entity, limit=20):
                    if msg is None:
                        continue
                    file_content = ""
                    file_name = ""
                    if msg.document:
                        file_content = await self._maybe_index_document(msg, cid, uname, title)
                        for attr in getattr(msg.document, "attributes", []) or []:
                            if hasattr(attr, "file_name") and attr.file_name:
                                file_name = str(attr.file_name)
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
                                "date": msg.date.isoformat() if msg.date else "",
                            }
                        )
                    elif msg.message:
                        results.append(
                            {
                                "type": "message",
                                "chat_id": cid,
                                "outgoing": bool(msg.out),
                                "date": msg.date.isoformat() if msg.date else "",
                                "text": msg.message[:400],
                            }
                        )
            except Exception as exc:
                results.append({"type": "error", "error": str(exc)})
            return results

        results = []
        async for msg in self._client.iter_messages(None, search=cleaned, limit=limit):
            if msg is None:
                continue
            chat = await msg.get_chat()
            chat_id = getattr(chat, "id", msg.chat_id)
            username = getattr(chat, "username", "") or ""
            title = (
                getattr(chat, "title", None)
                or " ".join(
                    p for p in (getattr(chat, "first_name", ""), getattr(chat, "last_name", "")) if p
                ).strip()
            )
            if msg.document:
                await self._maybe_index_document(msg, chat_id, username, title)
            results.append(
                {
                    "chat_id": chat_id,
                    "username": f"@{username}" if username else "",
                    "name": title,
                    "outgoing": bool(msg.out),
                    "date": msg.date.isoformat() if msg.date else "",
                    "text": (msg.message or "")[:400],
                }
            )
        results.extend(self._storage.search_supplier_files(cleaned, limit=5))
        return results

    async def send_manual_reply(
        self,
        user_id: int,
        text: str,
        username: str = "",
        mark_as_ai: bool = False,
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

        if mark_as_ai and resolved_uid > 0:
            self._ai_sending_chats[resolved_uid] = self._ai_sending_chats.get(resolved_uid, 0) + 1
        try:
            sent = await self._client.send_message(target, text)
            real_uid = int(getattr(sent, "chat_id", None) or resolved_uid or user_id or 0)
            if real_uid <= 0 and isinstance(target, str):
                try:
                    ent = await self._client.get_entity(target)
                    real_uid = int(getattr(ent, "id", 0) or 0)
                except Exception:
                    pass
            if real_uid > 0:
                if mark_as_ai:
                    self._storage.record_ai_sent_id(real_uid, getattr(sent, "id", None))
                self._storage.add_message(real_uid, "assistant", text, tg_msg_id=sent.id)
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
        if not isinstance(chat_id, int) or chat_id <= 0 or chat_id == self._self_id:
            return
        msg_id = getattr(event.message, "id", None)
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
                    scope="public",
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
        if sender.bot or sender.id == self._self_id:
            return

        user_id = sender.id
        username = sender.username or ""
        full_name = " ".join(part for part in (sender.first_name, sender.last_name) if part).strip()
        customer = self._storage.upsert_customer(user_id, username, full_name)

        text = (event.message.message or "").strip()
        if event.message.photo:
            try:
                raw_bytes = await event.message.download_media(bytes)
                if isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= 4 * 1024 * 1024:
                    b64 = base64.b64encode(bytes(raw_bytes)).decode("ascii")
                    self._pending_images[user_id] = (b64, "image/jpeg")
                    self._storage.update_customer_evidence(
                        user_id,
                        wallet_proof_seen=True,
                        wallet_note=text[:180] or "uploaded_photo",
                    )
            except Exception as exc:
                logger.warning("Failed to download incoming photo from %s: %s", user_id, exc)

        if text:
            m_tx = re.search(r"\b(?:0x)?[0-9a-fA-F]{64}\b", text)
            m_bot_id = re.search(r"\b(\d{6,15})\b", text)
            if m_tx or ("id" in text.lower() and m_bot_id):
                self._storage.update_customer_evidence(
                    user_id,
                    tx_id=m_tx.group(0) if m_tx else "",
                )

        if event.message.document:
            await self._maybe_index_document(event.message, user_id, username, full_name)

        if not text:
            if event.message.media:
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

        # Fetch live recent messages directly from Telegram so AI always sees the full thread
        live_msgs = []
        try:
            async for m in self._client.iter_messages(user_id, limit=25):
                if m is None:
                    continue
                if m.document:
                    await self._maybe_index_document(m, user_id, customer.username or "", customer.full_name)
                m_text = (m.message or "").strip()
                if not m_text and m.media:
                    m_text = "[Customer sent an image/attachment]" if not m.out else "[Sent attachment]"
                if not m_text:
                    continue
                m_dt = m.date
                if m_dt is not None and m_dt.tzinfo is None:
                    m_dt = m_dt.replace(tzinfo=timezone.utc)
                m_ts = m_dt.isoformat() if m_dt else ""
                m_role = "assistant" if m.out else "user"
                self._storage.add_message(user_id, m_role, m_text, tg_msg_id=m.id, created_at=m_ts)
                if m_role == "assistant" and self._storage.is_human_owner_msg(user_id, getattr(m, "id", None)):
                    m_text = f"[رد المالك البشري — له الأولوية القصوى]: {m_text}"
                live_msgs.append((m_role, m_text, m_ts))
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
        evolved_knowledge = self._storage.get_evolved_knowledge(include_admin_only=False)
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
                sent = await self._client.send_message(user_id, safe_text)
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
        except (AuthKeyUnregisteredError, SessionExpiredError, SessionRevokedError) as exc:
            logger.error("Support session became invalid: %s", exc)
            await self.stop()
            await self._on_notify_admin(
                "🚨 انتهت صلاحية سيشن حساب الدعم الفني أو تم تسجيل الخروج!\n"
                "استخدم `/set_session` أو `/login` لإعادة ربط الحساب."
            )
