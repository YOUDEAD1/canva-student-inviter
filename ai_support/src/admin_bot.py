from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from telethon import Button, TelegramClient, events
from telethon.errors import (
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

from .ai_client import AIClient
from .config import AppConfig
from .storage import CustomerState, SupportStorage
from .support_worker import SessionInvalidError, SupportWorker

logger = logging.getLogger(__name__)


@dataclass
class LoginFlowState:
    step: str  # "phone" | "code" | "password"
    client: Optional[TelegramClient] = None
    phone: str = ""
    phone_code_hash: str = ""


class AdminBot:
    """Telegram management bot for configuring sessions, syncing history, AI state, and manual replies."""

    def __init__(
        self,
        config: AppConfig,
        storage: SupportStorage,
        ai_client: AIClient,
    ) -> None:
        self._config = config
        self._storage = storage
        self._ai = ai_client
        self._bot = TelegramClient(
            "data/admin_bot",
            config.tg_api_id,
            config.tg_api_hash,
        )
        self._worker = SupportWorker(
            config=config,
            storage=storage,
            ai_client=ai_client,
            on_notify_admin=self.notify_admins,
            on_escalate=self._handle_escalation,
        )
        self._login_flows: dict[int, LoginFlowState] = {}
        self._awaiting_api_key: set[int] = set()
        self._awaiting_session: set[int] = set()

    async def start(self) -> None:
        self._config.db_path.parent.mkdir(parents=True, exist_ok=True)
        for saved_key in self._storage.get_ai_api_keys():
            self._ai.add_api_key(saved_key)
        await self._bot.start(bot_token=self._config.tg_bot_token)
        self._bot.add_event_handler(self._on_message, events.NewMessage(incoming=True))
        self._bot.add_event_handler(self._on_callback, events.CallbackQuery())

        session = self._storage.get_support_session() or self._config.initial_support_session
        if session:
            try:
                label = await self._worker.start(session)
                self._storage.save_support_session(session)
                await self.notify_admins(f"✅ تم تشغيل حساب الدعم الفني بنجاح:\n`{label}`")
                if self._config.auto_sync_history:
                    summary = await self._worker.sync_account_history(analyze_style=True)
                    await self.notify_admins(
                        f"📥 تم مسح رسائل الحساب السابقة:\n"
                        f"- المحادثات: {summary['dialogs_synced']}\n"
                        f"- الرسائل الجديدة: {summary['messages_imported']}"
                    )
            except SessionInvalidError as exc:
                await self.notify_admins(
                    f"⚠️ السيشن المحفوظ غير صالح ({exc}). استخدم `/login` أو `/set_session` لربط الحساب."
                )
        else:
            await self.notify_admins(
                "👋 البوت الإداري جاهز. لا يوجد سيشن لحساب الدعم الفني حالياً.\n"
                "استخدم `/login` لتسجيل الدخول برقم الهاتف أو `/set_session <STRING>`."
            )

        logger.info("AdminBot is running")
        await self._bot.run_until_disconnected()

    async def stop(self) -> None:
        for flow in self._login_flows.values():
            if flow.client and flow.client.is_connected():
                await flow.client.disconnect()
        self._login_flows.clear()
        await self._worker.stop()
        if self._bot.is_connected():
            await self._bot.disconnect()

    async def notify_admins(self, text: str) -> None:
        for admin_id in self._config.admin_user_ids:
            try:
                await self._bot.send_message(admin_id, text)
            except Exception as exc:
                logger.warning("Failed to notify admin %s: %s", admin_id, exc)

    async def _handle_escalation(
        self, customer: CustomerState, user_text: str, ai_reply: str
    ) -> None:
        handle = f"@{customer.username}" if customer.username else "بدون معرف"
        msg = (
            "🚨 **تحويل عميل للدعم البشري**\n"
            f"- الاسم: {customer.full_name or 'غير معروف'}\n"
            f"- المعرف: {handle}\n"
            f"- ID: `{customer.user_id}`\n\n"
            f"**آخر رسالة من العميل:**\n{user_text}\n\n"
            f"**رد البوت:**\n{ai_reply}\n\n"
            "تم إيقاف الرد التلقائي لهذا العميل.\n"
            f"للرد عليه عبر حساب الدعم:\n`/reply {customer.user_id} رسالتك هنا`\n"
            f"لإعادة تفعيل الذكاء الاصطناعي له:\n`/resume {customer.user_id}`"
        )
        await self.notify_admins(msg)

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        if not event.is_private or event.message is None:
            return
        sender_id = event.sender_id
        if sender_id not in self._config.admin_user_ids:
            return

        text = (event.message.message or "").strip()
        if not text:
            return

        if text.startswith("/cancel"):
            self._awaiting_api_key.discard(sender_id)
            self._awaiting_session.discard(sender_id)
            await self._cancel_login(sender_id, event)
            return

        if sender_id in self._awaiting_api_key and not text.startswith("/"):
            self._awaiting_api_key.discard(sender_id)
            await self._cmd_add_key(text, event)
            return

        if sender_id in self._awaiting_session and not text.startswith("/"):
            self._awaiting_session.discard(sender_id)
            await self._cmd_set_session(text, event)
            return

        if sender_id in self._login_flows and not text.startswith("/"):
            await self._continue_login_flow(sender_id, text, event)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"/start", "/help"}:
            await event.reply(
                "👋 أهلاً بك في نظام الدعم الفني الذكي لـ **LARA STOCK**.\nاضغط الزر بالأسفل لفتح لوحة التحكم الموحدة:",
                buttons=[[Button.inline("⚙️ لوحة تحكم الأدمن (الكل في مكان واحد)", b"admin:panel")]],
            )
        elif cmd in {"/settings", "/admin"}:
            await event.reply(self._help_text(), buttons=self._settings_buttons())
        elif cmd == "/keys":
            await self._send_keys_panel(event)
        elif cmd == "/add_key":
            await self._cmd_add_key(arg, event)
        elif cmd == "/del_key":
            await self._cmd_del_key(arg, event)
        elif cmd == "/status":
            await self._cmd_status(event)
        elif cmd == "/set_session":
            await self._cmd_set_session(arg, event)
        elif cmd == "/login":
            await self._cmd_login(sender_id, event)
        elif cmd == "/logout":
            await self._cmd_logout(event)
        elif cmd == "/sync_history":
            await self._cmd_sync_history(event)
        elif cmd == "/ai_on":
            self._storage.set_global_ai_enabled(True)
            await event.reply("✅ تم تفعيل الرد التلقائي بالذكاء الاصطناعي.")
        elif cmd == "/ai_off":
            self._storage.set_global_ai_enabled(False)
            await event.reply("⏸ تم إيقاف الرد التلقائي بالذكاء الاصطناعي مؤقتاً.")
        elif cmd == "/pause":
            await self._cmd_toggle_customer(arg, paused=True, event=event)
        elif cmd == "/resume":
            await self._cmd_toggle_customer(arg, paused=False, event=event)
        elif cmd == "/reply":
            await self._cmd_manual_reply(arg, event)
        elif cmd == "/escalated":
            await self._cmd_list_escalated(event)
        elif cmd == "/reload_kb":
            size = self._ai.reload_knowledge()
            await event.reply(f"🔄 تم إعادة تحميل ملفات ومعلومات المتجر ({size} حرف).")
        else:
            await event.reply("أمر غير معروف. أرسل `/help` لعرض الأوامر المتاحة.")

    @staticmethod
    async def _reply(event, text: str, buttons=None) -> None:
        if hasattr(event, "reply") and not hasattr(event, "query"):
            await event.reply(text, buttons=buttons)
        else:
            await event.respond(text, buttons=buttons)

    async def _cmd_status(self, event) -> None:
        stats = self._storage.get_stats()
        ai_state = "مفعّل ✅" if self._storage.is_global_ai_enabled() else "متوقف ⏸"
        account_state = (
            f"متصل ✅ (`{self._worker.account_label}`)"
            if self._worker.is_connected
            else "غير متصل ❌"
        )
        style_state = "متوفر ✅" if self._storage.get_learned_style() else "غير مستخلص بعد"
        await self._reply(
            event,
            "📊 **حالة النظام**\n"
            f"- حساب الدعم الفني: {account_state}\n"
            f"- الذكاء الاصطناعي: {ai_state}\n"
            f"- الموديل: `{self._config.ai_provider}` / `{self._config.ai_model}`\n"
            f"- قاعدة بيانات المتجر: `{self._config.store_db_mode}`\n"
            f"- أسلوب الدعم المستخلص: {style_state}\n"
            f"- إجمالي العملاء: {stats['customers']}\n"
            f"- إجمالي الرسائل: {stats['messages']}\n"
            f"- المحادثات الموقوفة/المحولة: {stats['paused_or_escalated']}",
        )

    async def _cmd_sync_history(self, event) -> None:
        if not self._worker.is_connected:
            await self._reply(event, "❌ حساب الدعم الفني غير متصل حالياً.")
            return
        await self._reply(event, "⏳ جاري قراءة المحادثات السابقة في الحساب وتحليل أسلوب الدعم...")
        try:
            summary = await self._worker.sync_account_history(analyze_style=True)
            await self._reply(
                event,
                "✅ اكتملت قراءة الرسائل السابقة:\n"
                f"- المحادثات الممسوحة: {summary['dialogs_synced']}\n"
                f"- الرسائل المستوردة: {summary['messages_imported']}",
            )
        except Exception as exc:
            await self._reply(event, f"❌ تعذر مسح السجل: `{exc}`")

    async def _cmd_set_session(self, session_str: str, event: events.NewMessage.Event) -> None:
        if not session_str:
            await event.reply("الاستخدام: `/set_session <TELETHON_STRING_SESSION>`")
            return
        try:
            label = await self._worker.start(session_str)
            self._storage.save_support_session(session_str)
            await event.reply(f"✅ تم ربط وتشغيل حساب الدعم الفني:\n`{label}`")
            if self._config.auto_sync_history:
                summary = await self._worker.sync_account_history(analyze_style=True)
                await event.reply(
                    f"📥 تم مسح السجل السابق ({summary['dialogs_synced']} محادثة، {summary['messages_imported']} رسالة)."
                )
        except SessionInvalidError as exc:
            await event.reply(f"❌ فشل التحقق من السيشن: {exc}")
        except Exception as exc:
            await event.reply(f"❌ خطأ أثناء تشغيل السيشن: `{exc}`")

    async def _cmd_login(self, admin_id: int, event: events.NewMessage.Event) -> None:
        await self._cleanup_login_flow(admin_id)
        client = TelegramClient(
            StringSession(),
            self._config.tg_api_id,
            self._config.tg_api_hash,
        )
        await client.connect()
        self._login_flows[admin_id] = LoginFlowState(step="phone", client=client)
        await event.reply(
            "📱 أرسل الآن رقم هاتف حساب الدعم الفني بالصيغة الدولية (مثال: `+9665XXXXXXXX`).\n"
            "لإلغاء العملية أرسل `/cancel`."
        )

    async def _continue_login_flow(
        self, admin_id: int, text: str, event: events.NewMessage.Event
    ) -> None:
        flow = self._login_flows.get(admin_id)
        if flow is None or flow.client is None:
            return

        if flow.step == "phone":
            phone = text.replace(" ", "")
            try:
                sent = await flow.client.send_code_request(phone)
                flow.phone = phone
                flow.phone_code_hash = sent.phone_code_hash
                flow.step = "code"
                await event.reply(
                    "🔑 تم إرسال كود التحقق إلى حساب تليجرام. أرسل الكود الآن (يمكنك كتابته مع مسافات مثل `1 2 3 4 5` لتجنب حظره)."
                )
            except PhoneNumberInvalidError:
                await event.reply("❌ رقم الهاتف غير صحيح. أعد إرساله أو أرسل `/cancel`.")
            except Exception as exc:
                await self._cleanup_login_flow(admin_id)
                await event.reply(f"❌ تعذر إرسال الكود: `{exc}`")
            return

        if flow.step == "code":
            code = text.replace(" ", "").replace("-", "")
            try:
                await flow.client.sign_in(
                    phone=flow.phone,
                    code=code,
                    phone_code_hash=flow.phone_code_hash,
                )
                await self._finalize_login(admin_id, flow, event)
            except SessionPasswordNeededError:
                flow.step = "password"
                await event.reply("🔐 الحساب محمي بكلمة مرور (2FA). أرسل كلمة المرور الآن:")
            except (PhoneCodeInvalidError, PhoneCodeExpiredError):
                await event.reply("❌ الكود غير صحيح أو منتهي. أعد إرسال الكود أو `/cancel`.")
            except Exception as exc:
                await self._cleanup_login_flow(admin_id)
                await event.reply(f"❌ فشل تسجيل الدخول: `{exc}`")
            return

        if flow.step == "password":
            try:
                await flow.client.sign_in(password=text)
                await self._finalize_login(admin_id, flow, event)
            except Exception as exc:
                await event.reply(f"❌ كلمة المرور غير صحيحة أو حدث خطأ: `{exc}`")

    async def _finalize_login(
        self, admin_id: int, flow: LoginFlowState, event: events.NewMessage.Event
    ) -> None:
        assert flow.client is not None
        session_str = flow.client.session.save()
        await flow.client.disconnect()
        self._login_flows.pop(admin_id, None)

        label = await self._worker.start(session_str)
        self._storage.save_support_session(session_str)
        await event.reply(f"✅ تم تسجيل الدخول وحفظ السيشن وتشغيل الدعم الفني:\n`{label}`")
        if self._config.auto_sync_history:
            summary = await self._worker.sync_account_history(analyze_style=True)
            await event.reply(
                f"📥 تم مسح السجل السابق ({summary['dialogs_synced']} محادثة، {summary['messages_imported']} رسالة)."
            )

    async def _cancel_login(self, admin_id: int, event: events.NewMessage.Event) -> None:
        if admin_id in self._login_flows:
            await self._cleanup_login_flow(admin_id)
            await event.reply("تم إلغاء عملية تسجيل الدخول.")
        else:
            await event.reply("لا توجد عملية تسجيل دخول نشطة حالياً.")

    async def _cleanup_login_flow(self, admin_id: int) -> None:
        flow = self._login_flows.pop(admin_id, None)
        if flow and flow.client and flow.client.is_connected():
            await flow.client.disconnect()

    async def _cmd_logout(self, event: events.NewMessage.Event) -> None:
        await self._worker.stop()
        self._storage.clear_support_session()
        await event.reply("🔌 تم فصل حساب الدعم الفني ومسح السيشن المحفوظ.")

    async def _cmd_toggle_customer(
        self, arg: str, paused: bool, event: events.NewMessage.Event
    ) -> None:
        try:
            user_id = int(arg)
        except ValueError:
            cmd = "/pause" if paused else "/resume"
            await event.reply(f"الاستخدام: `{cmd} <USER_ID>`")
            return

        customer = self._storage.get_customer(user_id)
        if customer is None:
            await event.reply(f"لا يوجد عميل مسجل بالمعرف `{user_id}`.")
            return

        self._storage.set_customer_paused(
            user_id, paused=paused, escalated=None if paused else False
        )
        state = "إيقاف" if paused else "إعادة تفعيل"
        await event.reply(f"✅ تم {state} الرد التلقائي للعميل `{user_id}`.")

    async def _cmd_manual_reply(self, arg: str, event: events.NewMessage.Event) -> None:
        parts = arg.split(maxsplit=1)
        if len(parts) < 2:
            await event.reply("الاستخدام: `/reply <USER_ID> <نص الرسالة>`")
            return
        try:
            user_id = int(parts[0])
        except ValueError:
            await event.reply("معرف العميل يجب أن يكون رقماً.")
            return

        try:
            await self._worker.send_manual_reply(user_id, parts[1])
            await event.reply(f"✅ تم إرسال ردك إلى `{user_id}` من حساب الدعم الفني.")
        except Exception as exc:
            await event.reply(f"❌ تعذر إرسال الرد: `{exc}`")

    async def _cmd_list_escalated(self, event) -> None:
        items = self._storage.list_escalated_customers()
        if not items:
            await self._reply(event, "لا توجد محادثات موقوفة أو محولة حالياً.")
            return
        lines = ["📋 **المحادثات الموقوفة / المحولة للدعم البشري:**"]
        for c in items:
            handle = f"@{c.username}" if c.username else "-"
            lines.append(f"- `{c.user_id}` | {c.full_name or 'بدون اسم'} ({handle})")
        await self._reply(event, "\n".join(lines))

    def _settings_buttons(self) -> list[list[Button]]:
        ai_toggle_label = (
            "⏸ إيقاف الرد التلقائي (AI)"
            if self._storage.is_global_ai_enabled()
            else "🟢 تشغيل الرد التلقائي (AI)"
        )
        return [
            [
                Button.inline("📱 ربط سيشن حساب الدعم", b"admin:set_session"),
                Button.inline("🔑 إدارة مفاتيح AI", b"admin:keys"),
            ],
            [
                Button.inline("➕ إضافة مفتاح AI", b"admin:add_key"),
                Button.inline(ai_toggle_label, b"admin:ai_toggle"),
            ],
            [
                Button.inline("📥 مسح سجل الحساب", b"admin:sync_history"),
                Button.inline("📊 الحالة والإحصائيات", b"admin:status"),
            ],
            [
                Button.inline("🚨 المحادثات المحولة", b"admin:escalated"),
                Button.inline("🔄 تحديث ملفات المتجر", b"admin:reload_kb"),
            ],
        ]

    async def _on_callback(self, event: events.CallbackQuery.Event) -> None:
        if event.sender_id not in self._config.admin_user_ids:
            await event.answer("غير مصرح لك", alert=True)
            return

        data = event.data.decode("utf-8", errors="ignore")
        if data == "admin:panel":
            await event.answer()
            await event.respond(self._help_text(), buttons=self._settings_buttons())
        elif data == "admin:set_session":
            self._awaiting_session.add(event.sender_id)
            await event.answer()
            await event.respond(
                "📱 أرسل الآن **Telethon StringSession** الخاص بحساب الدعم الفني لربطه وتشغيله فوراً.\n"
                "للإلغاء أرسل `/cancel`."
            )
        elif data == "admin:ai_toggle":
            new_state = not self._storage.is_global_ai_enabled()
            self._storage.set_global_ai_enabled(new_state)
            await event.answer("تم تحديث حالة الذكاء الاصطناعي")
            await event.edit(self._help_text(), buttons=self._settings_buttons())
        elif data == "admin:sync_history":
            await event.answer()
            await self._cmd_sync_history(event)
        elif data == "admin:escalated":
            await event.answer()
            await self._cmd_list_escalated(event)
        elif data == "admin:keys":
            await event.answer()
            await self._send_keys_panel(event)
        elif data == "admin:add_key":
            self._awaiting_api_key.add(event.sender_id)
            await event.answer()
            await event.respond(
                "🔑 أرسل الآن مفتاح الـ API الجديد لإضافته إلى القائمة (مع الحفاظ على نفس ذاكرة المحادثات كما هي).\n"
                "للإلغاء أرسل `/cancel`."
            )
        elif data == "admin:status":
            await event.answer()
            await self._cmd_status(event)
        elif data == "admin:reload_kb":
            size = self._ai.reload_knowledge()
            await event.answer(f"تم التحديث ({size} حرف)", alert=True)

    async def _send_keys_panel(self, event) -> None:
        masked = self._ai.list_masked_keys()
        lines = ["🔑 **مفاتيح الذكاء الاصطناعي المسجلة (التدوير التلقائي):**"]
        for i, item in enumerate(masked, start=1):
            lines.append(f"{i}. `{item}`")
        lines.append("\nلإضافة مفتاح: `/add_key <KEY>` أو اضغط الزر بالأسفل.")
        lines.append("لحذف مفتاح: `/del_key <الرقم>`")
        buttons = [[Button.inline("➕ إضافة مفتاح AI", b"admin:add_key")]]
        if hasattr(event, "respond"):
            await event.respond("\n".join(lines), buttons=buttons)
        else:
            await event.reply("\n".join(lines), buttons=buttons)

    async def _cmd_add_key(self, key: str, event) -> None:
        if not key:
            await event.reply("الاستخدام: `/add_key <API_KEY>`")
            return
        added = self._ai.add_api_key(key)
        if not added:
            await event.reply("⚠️ المفتاح موجود مسبقاً أو غير صالح.")
            return
        self._storage.save_ai_api_keys(self._ai.get_api_keys())
        await event.reply(
            f"✅ تمت إضافة المفتاح بنجاح (الإجمالي: {len(self._ai.get_api_keys())} مفاتيح).\n"
            "ذاكرة المحادثات والعملاء بقيت كما هي بدون أي تغيير."
        )

    async def _cmd_del_key(self, arg: str, event) -> None:
        try:
            idx = int(arg)
        except ValueError:
            await event.reply("الاستخدام: `/del_key <رقم_المفتاح>`")
            return
        if not self._ai.remove_api_key(idx):
            await event.reply("❌ رقم غير صحيح أو لا يمكن حذف آخر مفتاح متبقٍ.")
            return
        self._storage.save_ai_api_keys(self._ai.get_api_keys())
        await event.reply(f"🗑 تم حذف المفتاح رقم {idx} (المتبقي: {len(self._ai.get_api_keys())}).")

    @staticmethod
    def _help_text() -> str:
        return (
            "🤖 **أوامر بوت إدارة الدعم الفني**\n\n"
            "- `/login` : تسجيل الدخول لحساب الدعم الفني عبر رقم الهاتف والكود\n"
            "- `/set_session <STRING>` : ربط الحساب مباشرة عبر Telethon StringSession\n"
            "- `/sync_history` : قراءة رسائل الحساب السابقة واستخلاص أسلوب الدعم\n"
            "- `/keys` | `/add_key` | `/del_key` : إدارة مفاتيح الـ AI بدون التأثير على الذاكرة\n"
            "- `/logout` : فصل الحساب ومسح السيشن\n"
            "- `/status` : عرض حالة الحساب والإحصائيات\n"
            "- `/ai_on` | `/ai_off` : تفعيل أو إيقاف الذكاء الاصطناعي للجميع\n"
            "- `/pause <user_id>` | `/resume <user_id>` : إيقاف أو استئناف الرد لعميل محدد\n"
            "- `/reply <user_id> <النص>` : إرسال رد يدوي للعميل عبر حساب الدعم\n"
            "- `/escalated` : عرض المحادثات المحولة للدعم البشري\n"
            "- `/reload_kb` : إعادة تحميل ملفات ومعلومات المتجر"
        )
