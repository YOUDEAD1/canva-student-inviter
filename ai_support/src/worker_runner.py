from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from .ai_client import AIClient
from .config import AppConfig
from .premium_emojis import PremiumEmojiSyncManager, build_emoji_catalog_from_db
from .storage import CustomerState, SupportStorage
from .support_worker import SessionDuplicatedError, SessionInvalidError, SupportWorker

logger = logging.getLogger(__name__)


def _clean_session(raw: str) -> str:
    return "".join(str(raw or "").replace("\u2014", "--").replace("\u2013", "--").split())


def _session_sha256(raw: str) -> str:
    cleaned = _clean_session(raw)
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest() if cleaned else ""


class MongoSessionLease:
    """Distributed MongoDB lease ensuring at most one instance uses a Telethon session at a time."""

    def __init__(
        self,
        collection: Any,
        *,
        owner_id: Optional[str] = None,
        ttl_seconds: float = 45.0,
    ) -> None:
        self._col = collection
        self._host = socket.gethostname()[:48]
        self._pid = os.getpid()
        self._owner_id = owner_id or f"{self._host}:{self._pid}:{uuid.uuid4().hex[:8]}"
        self._ttl_seconds = max(15.0, float(ttl_seconds))

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @staticmethod
    def lease_key(session_sha: str) -> str:
        return f"ai_support_session:{session_sha[:24]}"

    def acquire(self, session_sha: str) -> tuple[bool, str]:
        if not session_sha:
            return False, "empty session hash"
        key = self.lease_key(session_sha)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self._ttl_seconds)
        try:
            doc = self._col.find_one_and_update(
                {
                    "_id": key,
                    "$or": [
                        {"owner": self._owner_id},
                        {"expires_at": {"$lte": now}},
                    ],
                },
                {
                    "$set": {
                        "owner": self._owner_id,
                        "host": self._host,
                        "pid": self._pid,
                        "session_sha": session_sha,
                        "heartbeat_at": now,
                        "expires_at": expires,
                    },
                    "$setOnInsert": {"acquired_at": now},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            if isinstance(doc, dict) and doc.get("owner") == self._owner_id:
                return True, ""
            return False, "lease held by another worker"
        except DuplicateKeyError:
            holder = self._col.find_one({"_id": key}) or {}
            holder_owner = str(holder.get("owner") or "unknown")
            holder_exp = holder.get("expires_at")
            return False, f"owner={holder_owner}, expires_at={holder_exp}"
        except PyMongoError as exc:
            logger.warning("Session lease acquire Mongo error: %s", exc)
            return False, f"mongo error: {exc}"

    def renew(self, session_sha: str) -> Optional[bool]:
        """Extend an active lease. Returns True if owned, False if lost, None on transient DB error."""
        if not session_sha:
            return False
        key = self.lease_key(session_sha)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self._ttl_seconds)
        try:
            doc = self._col.find_one_and_update(
                {"_id": key, "owner": self._owner_id},
                {"$set": {"heartbeat_at": now, "expires_at": expires}},
                return_document=ReturnDocument.AFTER,
            )
            return bool(isinstance(doc, dict) and doc.get("owner") == self._owner_id)
        except PyMongoError as exc:
            logger.warning("Session lease renew transient Mongo error: %s", exc)
            return None

    def release(self, session_sha: str) -> None:
        if not session_sha:
            return
        try:
            self._col.delete_one({"_id": self.lease_key(session_sha), "owner": self._owner_id})
        except Exception as exc:
            logger.debug("Session lease release skipped: %s", exc)


class MongoWorkerRunner:
    """Runs SupportWorker controlled by LARA STOCK's MongoDB ai_support_config (no Bot getUpdates polling)."""

    def __init__(
        self,
        config: AppConfig,
        storage: SupportStorage,
        ai_client: AIClient,
    ) -> None:
        self._config = config
        self._storage = storage
        self._ai = ai_client
        self._http = httpx.AsyncClient(timeout=15.0)
        self._mongo = MongoClient(config.mongo_uri, serverSelectionTimeoutMS=8000)
        self._db = self._mongo[config.mongo_db_name]
        self._worker = SupportWorker(
            config=config,
            storage=storage,
            ai_client=ai_client,
            on_notify_admin=self._notify_admins,
            on_escalate=self._handle_escalation,
        )
        self._worker.set_bot_credit_notify_callback(self._notify_bot_credit_fallback)
        self._worker.set_session_invalidated_callback(self._on_worker_session_invalidated)
        self._lease = MongoSessionLease(self._db["runtime_leases"], ttl_seconds=45.0)
        self._active_session: str = ""
        self._active_session_sha: str = ""
        self._dead_session_hashes: set[str] = set()
        self._notified_dead_hashes: set[str] = set()
        self._next_connect_retry_mono: float = 0.0
        self._connect_fail_streak: int = 0
        self._last_lease_renew_mono: float = 0.0
        self._running = False
        self._tick_count = 0
        self._emoji_sync = PremiumEmojiSyncManager()
        self._emoji_sync_task: Optional[asyncio.Task[None]] = None
        self._history_sync_task: Optional[asyncio.Task[None]] = None

    async def _notify_bot_credit_fallback(
        self,
        target_uid: int,
        amount_usd: float,
        tx_id: str,
        method_label: str,
        new_balance: float,
        notice_kind: str = "deposit",
        extra_note: str = "",
    ) -> None:
        """Send Store Bot user receipt & Admin/Owner alerts for deposits, refunds, or unknown supplier questions."""
        url = f"https://api.telegram.org/bot{self._config.tg_bot_token}/sendMessage"
        kind = str(notice_kind).lower()
        if kind == "unknown_supplier":
            ask_msg = (
                f"❓ <b>مطلوب تحديد مزوّد المنتج للتعويض (سيُحفظ للمستقبل)</b>\n\n"
                f"📦 المنتج: <b>{html.escape(method_label)}</b>\n"
                f"🧾 الطلب: <code>{html.escape(tx_id[:64])}</code>\n"
                f"👤 العميل: <code>{int(target_uid)}</code>\n"
                f"📝 التفاصيل: {html.escape(extra_note[:220])}\n\n"
                f"✏️ <b>لتعليمه الآن وللمستقبل</b> افتح <b>Admin AI</b> (أو اكتب في الرسائل المحفوظة بحساب الدعم):\n"
                f"<code>مزود منتج {html.escape(method_label[:40])} هو @username</code>\n"
                f"وسأحفظه في قاعدة البيانات للأبد وأرسل له الطلب مع الصور تلقائياً!"
            )
            admin_ids = await asyncio.to_thread(self._get_all_admin_ids)
            for admin_id in admin_ids:
                try:
                    await self._http.post(url, json={"chat_id": admin_id, "text": ask_msg, "parse_mode": "HTML"})
                except Exception:
                    pass
            return

        is_refund = kind == "refund"
        try:
            u_doc = await asyncio.to_thread(
                lambda: self._db["users"].find_one({"user_id": int(target_uid)}, {"lang": 1, "ui_lang": 1, "username": 1}) or {}
            )
            u_lang = str(u_doc.get("ui_lang") or u_doc.get("lang") or "ar").lower()
            if is_refund:
                if u_lang == "en":
                    user_msg = (
                        f"🔄 <b>Order Refund Credited to Your Balance</b>\n\n"
                        f"💵 Amount Credited: <b>+${amount_usd:.2f}</b>\n"
                        f"🧾 Order: <code>{html.escape(tx_id[:64])}</code>\n"
                        f"📦 Item: {html.escape(method_label)}\n"
                        f"💼 New Balance: <b>${new_balance:.2f}</b>"
                    )
                else:
                    user_msg = (
                        f"🔄 <b>تم إرجاع ثمن الطلب إلى رصيدك تلقائياً</b>\n\n"
                        f"💵 المبلغ المُضاف: <b>+${amount_usd:.2f}</b>\n"
                        f"🧾 رقم الطلب: <code>{html.escape(tx_id[:64])}</code>\n"
                        f"📦 التفاصيل: {html.escape(method_label)}\n"
                        f"💼 رصيدك الحالي: <b>${new_balance:.2f}</b>"
                    )
            elif u_lang == "en":
                user_msg = (
                    f"✅ <b>Deposit Confirmed!</b>\n\n"
                    f"💰 Added: <b>+${amount_usd:.2f}</b>\n"
                    f"💼 Current Balance: <b>${new_balance:.2f}</b>\n"
                    f"🆔 TX: <code>{html.escape(tx_id[:60])}</code>"
                )
            else:
                user_msg = (
                    f"✅ <b>تم تأكيد شحن رصيدك بنجاح!</b>\n\n"
                    f"💰 المبلغ المضاف: <b>+${amount_usd:.2f}</b>\n"
                    f"💼 رصيدك الحالي: <b>${new_balance:.2f}</b>\n"
                    f"🆔 المعاملة: <code>{html.escape(tx_id[:60])}</code>"
                )
            await self._http.post(url, json={"chat_id": int(target_uid), "text": user_msg, "parse_mode": "HTML"})
        except Exception as exc:
            logger.warning("Failed customer bot credit notice for %s: %s", target_uid, exc)

        if is_refund:
            adm_msg = (
                f"🔄 <b>تم تعويض العميل بسعر شرائه الفعلي (بعد استرداد المزود)</b>\n\n"
                f"👤 العميل: <code>{int(target_uid)}</code>\n"
                f"💰 المبلغ المُرجع للعميل: <b>+${amount_usd:.2f}</b>\n"
                f"💼 الرصيد الجديد: <b>${new_balance:.2f}</b>\n"
                f"🧾 الطلب: <code>{html.escape(tx_id[:70])}</code>\n"
                f"📦 المنتج: {html.escape(method_label)}"
            )
        else:
            adm_msg = (
                f"✅ <b>تمت إضافة الرصيد عبر الدعم الذكي (من البوت)</b>\n\n"
                f"👤 العميل: <code>{int(target_uid)}</code>\n"
                f"💰 المبلغ المضاف: <b>+${amount_usd:.2f}</b>\n"
                f"💼 الرصيد الجديد: <b>${new_balance:.2f}</b>\n"
                f"💳 الطريقة: {html.escape(method_label)}\n"
                f"🆔 TX: <code>{html.escape(tx_id[:70])}</code>"
            )
        admin_ids = await asyncio.to_thread(self._get_all_admin_ids)
        for admin_id in admin_ids:
            try:
                await self._http.post(url, json={"chat_id": admin_id, "text": adm_msg, "parse_mode": "HTML"})
            except Exception:
                pass

    def _get_all_admin_ids(self) -> list[int]:
        ids: set[int] = set(self._config.admin_user_ids)
        try:
            sec = self._db["settings"].find_one({"key": "sec_known_admins"}, {"value": 1})
            if sec and isinstance(sec.get("value"), list):
                for val in sec["value"]:
                    if val is not None:
                        ids.add(int(val))
            for doc in self._db["users"].find({"is_admin": {"$in": [True, 1]}}, {"user_id": 1}):
                if doc.get("user_id") is not None:
                    ids.add(int(doc["user_id"]))
            for doc in self._db["admins"].find({}, {"user_id": 1, "telegram_id": 1}):
                val = doc.get("user_id") or doc.get("telegram_id")
                if val is not None:
                    ids.add(int(val))
        except Exception as exc:
            logger.warning("Failed to load admins from MongoDB: %s", exc)
        return sorted(ids)

    async def _notify_admins(self, text: str, reply_markup: dict | None = None) -> None:
        url = f"https://api.telegram.org/bot{self._config.tg_bot_token}/sendMessage"
        admin_ids = await asyncio.to_thread(self._get_all_admin_ids)
        for admin_id in admin_ids:
            try:
                payload: dict = {
                    "chat_id": admin_id,
                    "text": text,
                    "parse_mode": "Markdown",
                }
                if reply_markup is not None:
                    payload["reply_markup"] = reply_markup
                await self._http.post(url, json=payload)
            except Exception as exc:
                logger.warning("Failed to notify admin %s via Bot API: %s", admin_id, exc)

    async def _notify_admins_html(self, html_text: str) -> None:
        url = f"https://api.telegram.org/bot{self._config.tg_bot_token}/sendMessage"
        admin_ids = await asyncio.to_thread(self._get_all_admin_ids)
        for admin_id in admin_ids:
            try:
                await self._http.post(
                    url,
                    json={"chat_id": admin_id, "text": html_text, "parse_mode": "HTML"},
                )
            except Exception as exc:
                logger.warning("Failed HTML notify admin %s via Bot API: %s", admin_id, exc)

    async def _on_worker_session_invalidated(self, reason: str, is_duplicated: bool) -> None:
        ref = self._active_session or self._active_session_sha
        await self._invalidate_dead_session(ref, reason, is_duplicated=is_duplicated)

    async def _invalidate_dead_session(
        self, session_or_sha: str, reason: str, *, is_duplicated: bool
    ) -> None:
        """Stop client, release lease, purge/blacklist revoked session, and notify admins once."""
        cleaned = _clean_session(session_or_sha)
        sha = (
            cleaned
            if len(cleaned) == 64 and all(c in "0123456789abcdef" for c in cleaned.lower())
            else _session_sha256(cleaned)
        )
        if not sha:
            sha = self._active_session_sha

        if sha:
            self._dead_session_hashes.add(sha)

        await self._worker.stop()
        if sha:
            await asyncio.to_thread(self._lease.release, sha)
        if self._active_session_sha and self._active_session_sha != sha:
            await asyncio.to_thread(self._lease.release, self._active_session_sha)

        self._active_session = ""
        self._active_session_sha = ""
        self._connect_fail_streak = 0
        self._next_connect_retry_mono = 0.0

        try:
            local_sess = self._storage.get_support_session()
            if local_sess and (not sha or _session_sha256(local_sess) == sha):
                self._storage.clear_support_session()
        except Exception:
            pass

        status_txt = "تلف السيشن (اتصال من IP مزدوج) ❌" if is_duplicated else "خطأ في السيشن ❌"

        def _persist_revocation() -> None:
            cur = self._db["ai_support_config"].find_one({"_id": "main"}) or {}
            updates: dict[str, Any] = {
                "worker_status": status_txt,
                "worker_account": "غير مربوط",
                "worker_heartbeat": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "worker_error": str(reason)[:400],
            }
            if sha:
                updates["revoked_session_sha"] = sha
            cur_sess = _clean_session(str(cur.get("support_session") or ""))
            if cur_sess and (not sha or _session_sha256(cur_sess) == sha):
                updates["support_session"] = ""
            self._db["ai_support_config"].update_one({"_id": "main"}, {"$set": updates}, upsert=True)

        await asyncio.to_thread(_persist_revocation)

        dedup_key = sha or ("dup:" + str(reason)[:40])
        if dedup_key not in self._notified_dead_hashes:
            self._notified_dead_hashes.add(dedup_key)
            env_matches = bool(
                sha
                and self._config.initial_support_session
                and _session_sha256(self._config.initial_support_session) == sha
            )
            env_hint = (
                "\n⚠️ ملاحظة: نفس السيشن التالف موجود أيضاً في متغير <code>TG_SUPPORT_SESSION</code> على Render — احذفه أو حدّثه."
                if env_matches
                else ""
            )
            if is_duplicated:
                alert = (
                    "🚨 <b>تم إيقاف سيشن حساب الدعم (@LARA_V2) نهائياً من تيليجرام</b>\n\n"
                    "• <b>السبب:</b> تم استخدام نفس ملف/نص السيشن من <b>جهازين أو عنوانَي IP في نفس الوقت</b> "
                    "(<code>AuthKeyDuplicatedError</code>)، لذلك أبطله تيليجرام نهائياً.\n"
                    "• تم مسح السيشن التالف وإيقاف محاولات إعادة الاتصال لمنع الحظر.\n\n"
                    "🛠 <b>الحل المطلوب:</b>\n"
                    "1) تأكد أن حساب الدعم لا يعمل في أي سكريبت أو خادم آخر.\n"
                    "2) استخرج <b>Telethon StringSession</b> جديداً كلياً.\n"
                    "3) ادخل إلى <b>🤖 الدعم الفني AI ← 📱 ربط سيشن حساب الدعم</b> وأرسله."
                    f"{env_hint}"
                )
            else:
                alert = (
                    "🚨 <b>سيشن حساب الدعم الفني انتهت صلاحيته أو غير صالح</b>\n\n"
                    f"• <b>التفاصيل:</b> <code>{html.escape(str(reason)[:220])}</code>\n"
                    "• يرجى استخراج <b>StringSession</b> جديد وربطه من لوحة الدعم."
                    f"{env_hint}"
                )
            await self._notify_admins_html(alert)

    async def _handle_escalation(
        self, customer: CustomerState, user_text: str, ai_reply: str
    ) -> None:
        handle = f"@{customer.username}" if customer.username else "بدون معرف"
        msg = (
            "🚨 *تحويل عميل للدعم البشري*\n"
            f"- الاسم: {customer.full_name or 'غير معروف'}\n"
            f"- المعرف: {handle}\n"
            f"- ID: `{customer.user_id}`\n\n"
            f"*آخر رسالة من العميل:*\n{user_text}\n\n"
            f"*رد البوت:*\n{ai_reply}"
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "👤 ملف العميل / الشحن", "callback_data": f"ad_u_det_{customer.user_id}"},
                    {"text": "⏸ إيقاف الرد لهذا العميل", "callback_data": f"ad_aisup_pause_{customer.user_id}"},
                ]
            ]
        }
        await self._notify_admins(msg, reply_markup=markup)

    def _read_remote_config(self) -> dict:
        doc = self._db["ai_support_config"].find_one({"_id": "main"})
        return doc or {}

    def _write_worker_status(
        self,
        status: str,
        account: str,
        error: str = "",
        *,
        preserve_error: bool = False,
    ) -> None:
        updates: dict[str, Any] = {
            "worker_status": status,
            "worker_account": account,
            "worker_heartbeat": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        if not preserve_error:
            updates["worker_error"] = error
        self._db["ai_support_config"].update_one(
            {"_id": "main"},
            {"$set": updates},
            upsert=True,
        )

    async def _sync_once(self) -> None:
        cfg = await asyncio.to_thread(self._read_remote_config)

        # 1. Sync AI keys (supports adding and deleting keys without disturbing memory)
        remote_keys = [str(k) for k in (cfg.get("ai_api_keys") or []) if str(k).strip()]
        self._ai.sync_api_keys(self._config.ai_api_keys, remote_keys)

        # 2. Sync AI enabled state
        if "ai_enabled" in cfg:
            self._storage.set_global_ai_enabled(bool(cfg["ai_enabled"]))

        # 2b. Sync Owner/Admin rules saved via Admin AI into Support AI live
        rules_list: list[str] = []
        if "admin_ai_rules" in cfg:
            rules_list = [str(r).strip() for r in (cfg.get("admin_ai_rules") or []) if str(r).strip()]
            self._storage.set_admin_ai_rules(rules_list)

        # 2d. Sync active model preference & evolved knowledge bidirectionally (merge unique lessons)
        remote_model = str(cfg.get("support_gemini_model") or "auto").strip()
        self._storage.set_support_model_pref(remote_model)
        try:
            remote_ek = [x for x in (cfg.get("evolved_knowledge") or []) if isinstance(x, dict) and str(x.get("lesson") or "").strip()]
            local_ek = self._storage.get_evolved_knowledge(include_admin_only=True)
            seen_ek: set[str] = set()
            merged_ek: list[dict] = []
            for item in [*remote_ek, *local_ek]:
                key_norm = " ".join(str(item.get("lesson") or "").lower().split())[:60]
                if not key_norm or key_norm in seen_ek:
                    continue
                seen_ek.add(key_norm)
                merged_ek.append(item)
            merged_ek = merged_ek[-40:]
            if merged_ek != local_ek:
                self._storage.set_evolved_knowledge(merged_ek, sync_mongo=(len(merged_ek) > len(remote_ek)))
        except Exception:
            pass

        # 2e. Periodically refresh live store catalog snapshot (every ~60s)
        self._tick_count += 1
        if self._tick_count == 1 or self._tick_count % 12 == 0:
            try:
                snap = await self._ai._store_adapter.get_catalog_snapshot()
                if snap:
                    self._storage.set_catalog_snapshot(snap)
            except Exception:
                pass

        # 2c. Sync confidential supplier @handles / external store names & supplier user IDs
        try:
            import re as _re
            from urllib.parse import urlparse as _urlparse

            terms: list[str] = ["sunny_void_owner"]
            handles: set[str] = {"modymatar", "yakuzac4shoficial", "prodsellersupport", "sunny_void_owner"}
            sup_ids: list[int] = [int(x) for x in (cfg.get("supplier_user_ids") or []) if str(x).lstrip("-").isdigit()]
            for item in cfg.get("supplier_directory") or []:
                if isinstance(item, dict):
                    uh = str(item.get("username") or "").strip().lstrip("@").lower()
                    if uh:
                        handles.add(uh)
                        terms.append(uh)
                    if item.get("user_id") and str(item["user_id"]).lstrip("-").isdigit():
                        sup_ids.append(int(item["user_id"]))
            for st in self._db["ext_stores"].find({}, {"name": 1, "base_url": 1, "support_username": 1}):
                nm = str(st.get("name") or "").strip().lstrip("@")
                if nm:
                    terms.append(nm)
                    if " " not in nm:
                        handles.add(nm.lower())
                sup_u = str(st.get("support_username") or "").strip().lstrip("@")
                if sup_u:
                    terms.append(sup_u)
                    handles.add(sup_u.lower())
                host = (_urlparse(str(st.get("base_url") or "")).hostname or "").strip().lower()
                if host:
                    terms.append(host)
                    terms.append(host.split(".")[0])
            for tk in self._db["ai_replacement_tickets"].find({}, {"supplier_username": 1, "supplier_user_id": 1}).limit(80):
                if tk.get("supplier_username"):
                    su_l = str(tk["supplier_username"]).strip().lstrip("@").lower()
                    handles.add(su_l)
                    terms.append(su_l)
                if tk.get("supplier_user_id") and str(tk["supplier_user_id"]).lstrip("-").isdigit():
                    sup_ids.append(int(tk["supplier_user_id"]))
            for sc in self._db["ai_customers"].find({"is_supplier": True}, {"user_id": 1, "username": 1}):
                if sc.get("user_id"):
                    sup_ids.append(int(sc["user_id"]))
                if sc.get("username"):
                    su_l = str(sc["username"]).strip().lstrip("@").lower()
                    handles.add(su_l)
                    terms.append(su_l)
            ek_lessons = [str(it.get("lesson") or "") for it in (cfg.get("evolved_knowledge") or []) if isinstance(it, dict)]
            for r in [*rules_list, *ek_lessons]:
                for m in _re.finditer(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]{4,})", r):
                    h = m.group(1)
                    terms.append(h)
                    if h.lower() not in {"lara_v2", "larastock", "larastock_bot", "larastockbot"}:
                        handles.add(h.lower())
            self._storage.set_confidential_terms(terms)
            if handles:
                rx_list = [{"username": {"$regex": f"^{_re.escape(h)}$", "$options": "i"}} for h in handles]
                for col in ("ai_customers", "users"):
                    for d in self._db[col].find({"$or": rx_list}, {"user_id": 1}):
                        if d.get("user_id"):
                            sup_ids.append(int(d["user_id"]))
            self._storage.set_supplier_user_ids(sup_ids)
        except Exception:
            pass

        # 3. Handle asynchronous revocation detected inside Telethon background tasks
        revoked_info = self._worker.consume_revoked_error()
        if revoked_info is not None:
            await self._invalidate_dead_session(
                self._active_session or self._active_session_sha,
                revoked_info[0],
                is_duplicated=revoked_info[1],
            )
            return

        # 3a. Renew active distributed lease so split-brain containers never overlap on Telegram
        if self._active_session_sha and self._worker.is_connected:
            now_mono = time.monotonic()
            if now_mono - self._last_lease_renew_mono >= 10.0:
                lease_ok = await asyncio.to_thread(self._lease.renew, self._active_session_sha)
                if lease_ok is True:
                    self._last_lease_renew_mono = now_mono
                elif lease_ok is False:
                    logger.critical(
                        "Lost distributed Telethon session lease (%s); disconnecting immediately to prevent AuthKeyDuplicatedError!",
                        self._active_session_sha[:12],
                    )
                    await self._worker.stop()
                    self._active_session = ""
                    self._active_session_sha = ""
                    await asyncio.to_thread(
                        self._write_worker_status,
                        "بانتظار إغلاق النسخة السابقة ⏳",
                        "غير مربوط",
                        "تم فقدان قفل الجلسة الموزّع — جاري الانتظار لتجنب تعارض IP.",
                    )
                    return

        # 3b. Sync support session under atomic MongoDB session lease
        revoked_sha_db = str(cfg.get("revoked_session_sha") or "").strip()
        if revoked_sha_db:
            self._dead_session_hashes.add(revoked_sha_db)

        raw_desired = str(
            cfg.get("support_session")
            or self._storage.get_support_session()
            or self._config.initial_support_session
            or ""
        ).strip()
        desired_session = _clean_session(raw_desired)
        desired_sha = _session_sha256(desired_session)

        if desired_session and desired_sha in self._dead_session_hashes:
            if self._active_session:
                old_sha = self._active_session_sha
                await self._worker.stop()
                if old_sha:
                    await asyncio.to_thread(self._lease.release, old_sha)
                self._active_session = ""
                self._active_session_sha = ""
            await asyncio.to_thread(
                self._write_worker_status,
                "تلف السيشن (اتصال من IP مزدوج) ❌",
                "غير مربوط",
                preserve_error=True,
            )
            desired_session = ""
            desired_sha = ""

        need_connect = bool(desired_session) and (
            desired_session != self._active_session or not self._worker.is_connected
        )
        if not desired_session:
            if self._active_session or self._active_session_sha:
                old_sha = self._active_session_sha
                await self._worker.stop()
                if old_sha:
                    await asyncio.to_thread(self._lease.release, old_sha)
                self._active_session = ""
                self._active_session_sha = ""
            existing_status = str(cfg.get("worker_status") or "")
            existing_err = str(cfg.get("worker_error") or "")
            if existing_err and ("تلف السيشن" in existing_status or "خطأ في السيشن" in existing_status):
                await asyncio.to_thread(
                    self._write_worker_status,
                    existing_status,
                    "غير مربوط",
                    preserve_error=True,
                )
            else:
                await asyncio.to_thread(
                    self._write_worker_status, "متوقف (لا يوجد سيشن)", "غير مربوط", ""
                )
        elif need_connect:
            now_mono = time.monotonic()
            if now_mono < self._next_connect_retry_mono:
                pass
            else:
                if self._active_session_sha and self._active_session_sha != desired_sha:
                    old_sha = self._active_session_sha
                    await self._worker.stop()
                    await asyncio.to_thread(self._lease.release, old_sha)
                    self._active_session = ""
                    self._active_session_sha = ""

                acquired, holder_info = await asyncio.to_thread(self._lease.acquire, desired_sha)
                if not acquired:
                    logger.warning(
                        "Skipping Telethon connect: active session lease %s held (%s)",
                        desired_sha[:12],
                        holder_info,
                    )
                    await self._worker.stop()
                    self._active_session = ""
                    self._active_session_sha = ""
                    await asyncio.to_thread(
                        self._write_worker_status,
                        "بانتظار إغلاق النسخة السابقة ⏳",
                        "غير مربوط",
                        f"يوجد خادم/نسخة أخرى متصلة بنفس السيشن ({holder_info}). جاري الانتظار لحمايته من AuthKeyDuplicatedError.",
                    )
                else:
                    try:
                        label = await self._worker.start(desired_session)
                        self._connect_fail_streak = 0
                        self._next_connect_retry_mono = 0.0
                        self._active_session = desired_session
                        self._active_session_sha = desired_sha
                        self._last_lease_renew_mono = time.monotonic()
                        self._storage.save_support_session(desired_session)
                        await asyncio.to_thread(
                            self._write_worker_status, "متصل ويعمل ✅", label, ""
                        )
                        if self._config.auto_sync_history:
                            self._launch_history_sync(analyze_style=True, clear_sync_flag=False)
                    except SessionDuplicatedError as exc:
                        await self._invalidate_dead_session(
                            desired_session, str(exc), is_duplicated=True
                        )
                    except SessionInvalidError as exc:
                        await self._invalidate_dead_session(
                            desired_session, str(exc), is_duplicated=False
                        )
                    except Exception as exc:
                        await asyncio.to_thread(self._lease.release, desired_sha)
                        self._active_session = ""
                        self._active_session_sha = ""
                        self._connect_fail_streak += 1
                        backoff = min(60.0, 5.0 * (2 ** min(4, self._connect_fail_streak)))
                        self._next_connect_retry_mono = time.monotonic() + backoff
                        logger.warning(
                            "SupportWorker connect failed (retry in %.0fs): %s", backoff, exc
                        )
                        await asyncio.to_thread(
                            self._write_worker_status, "خطأ اتصال ⚠️", "غير مربوط", str(exc)
                        )
        else:
            status = "متصل ويعمل ✅" if self._worker.is_connected else "بانتظار ربط السيشن ⏳"
            account = self._worker.account_label or "غير مربوط"
            await asyncio.to_thread(self._write_worker_status, status, account, "")

        # 3b. Refresh Telegram Premium UI/brand emoji map into SupportWorker & sync missing product emojis via @LARA_V2
        if self._tick_count == 1 or self._tick_count % 120 == 0:
            try:
                ui_map, brand_map = await asyncio.to_thread(build_emoji_catalog_from_db, self._db)
                self._worker.set_premium_emoji_catalog(ui_map, brand_map)
            except Exception as exc:
                logger.debug("Emoji catalog refresh skipped: %s", exc)

        emoji_req = bool(cfg.get("emoji_sync_requested"))
        if self._worker.is_connected and (self._emoji_sync_task is None or self._emoji_sync_task.done()):
            should_run_emoji = emoji_req or (self._tick_count >= 3 and self._emoji_sync._last_sync_at is None) or (self._tick_count % 2880 == 0)
            if should_run_emoji:
                self._emoji_sync_task = asyncio.create_task(self._run_premium_emoji_sync(force=emoji_req))

        # 4. Handle manual history sync request from LARA STOCK panel (non-blocking)
        if cfg.get("sync_requested") and self._worker.is_connected:
            self._launch_history_sync(analyze_style=True, clear_sync_flag=True)

        # 5. Handle global Telegram search request via shop_db
        search_q = str(cfg.get("search_query") or "").strip()
        if search_q:
            if self._worker.is_connected:
                search_err = ""
                try:
                    matches = await self._worker.search_telegram_messages(search_q, limit=15)
                except Exception as exc:
                    logger.warning("Live Telegram search failed (%s): %s", search_q, exc)
                    matches = []
                    search_err = str(exc)[:200]
                await asyncio.to_thread(
                    lambda: self._db["ai_support_config"].update_one(
                        {"_id": "main"},
                        {
                            "$set": {
                                "search_query": "",
                                "search_results": matches,
                                "search_error": search_err,
                                "search_completed_at": datetime.now(timezone.utc).isoformat(),
                            }
                        },
                    )
                )
            else:
                await asyncio.to_thread(
                    lambda: self._db["ai_support_config"].update_one(
                        {"_id": "main"},
                        {
                            "$set": {
                                "search_query": "",
                                "search_results": [],
                                "search_error": "worker_disconnected",
                                "search_completed_at": datetime.now(timezone.utc).isoformat(),
                            }
                        },
                    )
                )

        # 6. Handle queued outbound messages (e.g. supplier claims / customer corrections)
        pending_sends = cfg.get("pending_sends") or []
        if pending_sends and self._worker.is_connected:
            for item in pending_sends:
                try:
                    raw_tid = item.get("target_id")
                    target_id = int(raw_tid) if raw_tid is not None and str(raw_tid).lstrip("-").isdigit() else 0
                    target_uname = str(item.get("username") or "").strip().lstrip("@")
                    msg_text = str(item.get("text") or "").strip()
                    raw_puid = item.get("proof_from_user_id")
                    proof_uid = int(raw_puid) if raw_puid is not None and str(raw_puid).lstrip("-").isdigit() else 0
                    p_mids = [int(x) for x in (item.get("proof_msg_ids") or []) if str(x).isdigit()]
                    if (target_id or target_uname) and msg_text:
                        await self._worker.send_manual_reply(
                            target_id,
                            msg_text,
                            username=target_uname,
                            proof_from_user_id=proof_uid,
                            proof_msg_ids=p_mids,
                        )
                except Exception as exc:
                    logger.warning("Failed pending_send %s: %s", item, exc)
            await asyncio.to_thread(
                lambda: self._db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"pending_sends": []}}
                )
            )

    async def _run_premium_emoji_sync(self, *, force: bool = False) -> None:
        try:
            res = await self._emoji_sync.sync_catalog_and_missing_products(
                self._worker._client,
                self._db,
                self._ai,
                force=force,
            )
            ui_map, brand_map = await asyncio.to_thread(build_emoji_catalog_from_db, self._db)
            self._worker.set_premium_emoji_catalog(ui_map, brand_map)
            await asyncio.to_thread(
                lambda: self._db["ai_support_config"].update_one(
                    {"_id": "main"},
                    {"$set": {"emoji_sync_requested": False, "emoji_sync_last_result": res}},
                    upsert=True,
                )
            )
            if res.get("newly_discovered") or (force and (res.get("updated_local") or res.get("updated_ext"))):
                disc_lines = "\n".join(
                    f"• <b>{html.escape(str(d.get('brand', '')))}</b> ← <code>{html.escape(str(d.get('custom_emoji_id', '')))}</code> ({html.escape(str(d.get('sample_product', ''))[:40])})"
                    for d in (res.get("newly_discovered") or [])[:10]
                )
                note = (
                    f"🎨 <b>مزامنة إيموجيات البريميم للمنتجات عبر حساب الدعم (@LARA_V2)</b>\n"
                    f"• منتجات محلية محدّثة: <code>{res.get('updated_local', 0)}</code> | API: <code>{res.get('updated_ext', 0)}</code>\n"
                    f"• إيموجيات مكتشفة جديدة: <code>{len(res.get('newly_discovered') or [])}</code>\n"
                    + (f"\n{disc_lines}" if disc_lines else "")
                )
                await self._notify_admins(note)
        except Exception as exc:
            logger.warning("Premium emoji sync failed: %s", exc)
            try:
                await asyncio.to_thread(
                    lambda: self._db["ai_support_config"].update_one(
                        {"_id": "main"}, {"$set": {"emoji_sync_requested": False}}
                    )
                )
            except Exception:
                pass

    def _launch_history_sync(self, *, analyze_style: bool = True, clear_sync_flag: bool = False) -> None:
        if self._history_sync_task is not None and not self._history_sync_task.done():
            return

        async def _runner() -> None:
            try:
                if self._worker.is_connected:
                    await self._worker.sync_account_history(analyze_style=analyze_style)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Background sync_account_history failed: %s", exc)
            finally:
                if clear_sync_flag:
                    try:
                        await asyncio.to_thread(
                            lambda: self._db["ai_support_config"].update_one(
                                {"_id": "main"}, {"$set": {"sync_requested": False}}
                            )
                        )
                    except Exception:
                        pass

        self._history_sync_task = asyncio.create_task(_runner())

    def request_stop(self) -> None:
        self._running = False

    async def start(self) -> None:
        self._running = True
        logger.info("MongoWorkerRunner started (owner=%s, controlled by LARA STOCK MongoDB)", self._lease.owner_id)
        while self._running:
            try:
                await self._sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Error in MongoWorkerRunner sync loop: %s", exc)
            if not self._running:
                break
            await asyncio.sleep(5.0)

    async def stop(self) -> None:
        self._running = False
        if self._history_sync_task is not None and not self._history_sync_task.done():
            self._history_sync_task.cancel()
        if self._emoji_sync_task is not None and not self._emoji_sync_task.done():
            self._emoji_sync_task.cancel()
        await self._worker.stop()
        if self._active_session_sha:
            await asyncio.to_thread(self._lease.release, self._active_session_sha)
        self._active_session = ""
        self._active_session_sha = ""
        await self._http.aclose()
        self._mongo.close()
