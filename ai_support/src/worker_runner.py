from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from pymongo import MongoClient

from .ai_client import AIClient
from .config import AppConfig
from .storage import CustomerState, SupportStorage
from .support_worker import SessionInvalidError, SupportWorker

logger = logging.getLogger(__name__)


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
        self._active_session: str = ""
        self._running = False

    async def _notify_admins(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._config.tg_bot_token}/sendMessage"
        for admin_id in self._config.admin_user_ids:
            try:
                await self._http.post(
                    url,
                    json={"chat_id": admin_id, "text": text, "parse_mode": "Markdown"},
                )
            except Exception as exc:
                logger.warning("Failed to notify admin %s via Bot API: %s", admin_id, exc)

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
        await self._notify_admins(msg)

    def _read_remote_config(self) -> dict:
        doc = self._db["ai_support_config"].find_one({"_id": "main"})
        return doc or {}

    def _write_worker_status(self, status: str, account: str, error: str = "") -> None:
        self._db["ai_support_config"].update_one(
            {"_id": "main"},
            {
                "$set": {
                    "worker_status": status,
                    "worker_account": account,
                    "worker_heartbeat": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                    "worker_error": error,
                }
            },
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

        # 3. Sync support session
        desired_session = str(
            cfg.get("support_session")
            or self._storage.get_support_session()
            or self._config.initial_support_session
            or ""
        ).strip()

        if desired_session != self._active_session:
            if not desired_session:
                await self._worker.stop()
                self._active_session = ""
                await asyncio.to_thread(
                    self._write_worker_status, "متوقف (لا يوجد سيشن)", "غير مربوط", ""
                )
            else:
                try:
                    label = await self._worker.start(desired_session)
                    self._active_session = desired_session
                    self._storage.save_support_session(desired_session)
                    await asyncio.to_thread(
                        self._write_worker_status, "متصل ويعمل ✅", label, ""
                    )
                    if self._config.auto_sync_history:
                        await self._worker.sync_account_history(analyze_style=True)
                except SessionInvalidError as exc:
                    self._active_session = ""
                    await asyncio.to_thread(
                        self._write_worker_status, "خطأ في السيشن ❌", "غير مربوط", str(exc)
                    )
                except Exception as exc:
                    await asyncio.to_thread(
                        self._write_worker_status, "خطأ اتصال ⚠️", "غير مربوط", str(exc)
                    )
        else:
            status = "متصل ويعمل ✅" if self._worker.is_connected else "بانتظار ربط السيشن ⏳"
            account = self._worker.account_label or "غير مربوط"
            await asyncio.to_thread(self._write_worker_status, status, account, "")

        # 4. Handle manual history sync request from LARA STOCK panel
        if cfg.get("sync_requested") and self._worker.is_connected:
            try:
                await self._worker.sync_account_history(analyze_style=True)
            finally:
                await asyncio.to_thread(
                    lambda: self._db["ai_support_config"].update_one(
                        {"_id": "main"}, {"$set": {"sync_requested": False}}
                    )
                )

        # 5. Handle global Telegram search request via shop_db
        search_q = str(cfg.get("search_query") or "").strip()
        if search_q and self._worker.is_connected:
            matches = await self._worker.search_telegram_messages(search_q, limit=15)
            await asyncio.to_thread(
                lambda: self._db["ai_support_config"].update_one(
                    {"_id": "main"},
                    {"$set": {"search_query": "", "search_results": matches}},
                )
            )

    async def start(self) -> None:
        self._running = True
        logger.info("MongoWorkerRunner started (controlled by LARA STOCK MongoDB)")
        while self._running:
            try:
                await self._sync_once()
            except Exception as exc:
                logger.exception("Error in MongoWorkerRunner sync loop: %s", exc)
            await asyncio.sleep(5.0)

    async def stop(self) -> None:
        self._running = False
        await self._worker.stop()
        await self._http.aclose()
        self._mongo.close()
