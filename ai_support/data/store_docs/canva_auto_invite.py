"""Canva Education Auto-Invite Bridge for LARA STOCK (YOUDEAD1/Lara-store).

Connects Telegram bot, Mini App / Website (single + cart checkout), and Developer
API orders for Canva invite products directly to the lightweight Render queue +
Windows Chrome cookie worker (canva-student-inviter).

Features:
- Works in both Telegram bot (confirm/change/skip flow matching ChatGPT UX) and
  Website / Mini App checkout (requires email automatically on Canva products).
- Strict admin-only access for Canva session/cookies, queue controls, manual
  sends, and product toggles (non-admins rejected and logged).
- Full support for all 13 store languages (ar, en, es, ru, zh, fr, tr, pt, de,
  id, hi, fa, vi) reading `ui_lang` first from `db.users`.
- Automatically inherits Telegram Premium custom emojis (`<tg-emoji>` and
  `icon_custom_emoji_id` button icons) from the store's ChatGPT section and
  theme (`db.custom_texts`, `db.cgpt_products`, and verified store slot IDs)
  with zero manual customization needed.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import threading
import time
from typing import Any, Callable, Optional

import requests
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

DEFAULT_CANVA_QUEUE_URL = "https://canva-student-inviter.onrender.com"

SUPPORTED_LANGS = ("ar", "en", "es", "ru", "zh", "fr", "tr", "pt", "de", "id", "hi", "fa", "vi")

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_EMAIL_FIND_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_CANVA_HINT_RE = re.compile(
    r"(?<![a-z0-9])canva(?![a-z0-9])|slot[_\s-]*canva|canva[_\s-]*slot|كانفا|كانفي|كانڤا|канва",
    re.IGNORECASE,
)
_CANVA_SLOT_EXACT_RE = re.compile(r"slot[_\s-]*canva|canva[_\s-]*slot", re.IGNORECASE)
_EMOJI_ID_RE = re.compile(r'emoji-id="(\d+)"')

_PENDING_LOCK = threading.Lock()
_PENDING_BUYERS: dict[int, dict[str, Any]] = {}

_EMOJI_CACHE_LOCK = threading.Lock()
_EMOJI_CACHE: dict[str, Any] = {"exp": 0.0, "texts": {}, "buttons": {}}

_BUTTON_CLS: Any = None
_DO_PURCHASE_FN: Optional[Callable[..., Any]] = None
_SESSION_TTL_SECONDS = 900

# Verified Telegram Premium custom emoji IDs from Lara-store's live ChatGPT section
# (shop_db.custom_texts & custom_buttons cg_*), bot.py (_WA_SLOT_SRC), and bot_theme.py.
_SLOT_DEFAULTS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "email": ("5253742260054409879", "✉️", ("cg_email_confirm", "cg_notice_10", "cg_notice_11")),
    "email_ask": ("5368554037320900698", "📩", ("cg_email_prompt",)),
    "prompt_ok": ("5456432998092133477", "✅", ()),
    "success": ("5206607081334906820", "✔️", ("cg_success", "buy_success")),
    "btn_ok": ("5364035134725043602", "✅", ()),
    "pending": ("5386367538735104399", "⌛", ("cg_notice_12", "cg_details", "dep_pending")),
    "cancel": ("5210952531676504517", "❌", ("cg_cancel", "cg_invite_failed", "dep_btn_cancel")),
    "warn": ("5447644880824181073", "⚠️", ("wrong_amount_msg",)),
    "auto": ("5287684458881756303", "🤖", ("cg_admin_purchase", "cg_subs_title")),
    "delivery": ("5258203794772085854", "⚡️", ("cg_page",)),
    "orders": ("5400090058030075645", "🧾", ()),
    "store": ("5278702045883292456", "🛍", ("cg_seats_broadcast", "store_title")),
    "stock": ("4997165157219043027", "📦", ("cg_page",)),
    "balance": ("5445353829304387411", "💳", ("dep_choose",)),
    "profile": ("5902335789798265487", "👤", ("cg_admin_purchase",)),
    "lock": ("5296369303661067030", "🔒", ("must_join",)),
    "admin": ("5217822164362739968", "🛡", ()),
    "refresh": ("5341715473882955310", "⚙️", ("cg_details",)),
    "copy": ("5271604874419647061", "🔗", ("dep_btn_copy_amount",)),
    "api": ("5282843764451195532", "🆔", ("api_welcome",)),
    "support": ("5395444784611480792", "✏️", ("cg_change", "cg_page")),
    "lang": ("5447410659077661506", "🌐", ()),
    "canva": ("6275971058054995473", "🎨", ()),
}

# Full localized buyer & security strings for all 13 store languages.
_TEXTS: dict[str, dict[str, str]] = {
    "ar": {
        "prompt_title": "تأكيد إيميل كانفا قبل الشراء (${price})",
        "prompt_product": "المنتج",
        "prompt_order": "الكمية / الطلب",
        "prompt_price": "السعر",
        "prompt_ask": "أرسل إيميل حساب كانفا أولاً — لن يُخصم الرصيد إلا بعد موافقتك على الإيميل:",
        "confirm_email": "الإيميل:",
        "confirm_order": "الطلب:",
        "confirm_q": "هل هذا الإيميل صحيح؟ سيتم خصم <b>${price}</b> وإرسال الدعوة تلقائياً بعد موافقتك.",
        "invalid_email": "بريد إلكتروني غير صالح. أرسل إيميل كانفا صحيحاً أو اكتب <code>/cancel</code>.",
        "resend_email": "أرسل إيميل كانفا الصحيح الآن (أو اكتب <code>/cancel</code>):",
        "queued_title": "تم الشراء وجدولة دعوة كانفا التلقائية!",
        "note_online": "سيصلك إشعار ورابط الدعوة فور إتمام الإرسال.",
        "note_offline": "الطلب محفوظ في الطابور وسيُرسل تلقائياً بمجرد تشغيل جهاز الإرسال.",
        "sent_title": "تم إرسال دعوة كانفا بنجاح!",
        "sent_footer": "تحقّق من بريدك الإلكتروني (وSpam) واقبل الدعوة، أو استخدم زر الانضمام المباشر بالأسفل.",
        "join_btn": "قبول دعوة كانفا",
        "failed_title": "تعذّر إرسال دعوة كانفا تلقائياً",
        "failed_footer": "تم إشعار الإدارة لإتمام التسليم لك يدوياً.",
        "queue_failed": "تم تسجيل طلبك ولكن تعذّرت إضافته للطابور التلقائي؛ تم إشعار الإدارة لتسليمه يدوياً.",
        "cancelled_no_charge": "تم إلغاء الشراء — لم يُخصم أي مبلغ من رصيدك.",
        "switched_manual": "تم تحويل طلبك للتسليم اليدوي عبر الإدارة.",
        "session_expired": "انتهت صلاحية هذا الإجراء أو تم تنفيذه بالفعل.",
        "btn_confirm": "نعم، موافق (شراء وإرسال)",
        "btn_change": "تغيير الإيميل",
        "btn_skip": "إلغاء الشراء",
        "admin_only": "هذه الأوامر وإعدادات جلسة كانفا مخصّصة للأدمن فقط.",
    },
    "en": {
        "prompt_title": "Confirm Canva Email Before Purchase (${price})",
        "prompt_product": "Product",
        "prompt_order": "Order / Qty",
        "prompt_price": "Price",
        "prompt_ask": "Send your Canva email first — nothing will be charged until you confirm it:",
        "confirm_email": "Email:",
        "confirm_order": "Order:",
        "confirm_q": "Is this email correct? <b>${price}</b> will be charged and the invite sent automatically after you confirm.",
        "invalid_email": "Invalid email address. Send a valid Canva email or type <code>/cancel</code>.",
        "resend_email": "Send the correct Canva email now (or type <code>/cancel</code>):",
        "queued_title": "Purchased & Canva invitation queued!",
        "note_online": "You will be notified with the invite link once sent.",
        "note_offline": "Queued and will send automatically as soon as the worker PC is online.",
        "sent_title": "Canva invitation sent!",
        "sent_footer": "Check your inbox (and Spam) to accept the invite, or use the direct join button below.",
        "join_btn": "Accept Canva Invite",
        "failed_title": "Automatic Canva invitation failed",
        "failed_footer": "Admins have been notified to complete delivery manually.",
        "queue_failed": "Order recorded, but auto-queuing failed; admins were notified for manual delivery.",
        "cancelled_no_charge": "Purchase cancelled — nothing was charged.",
        "switched_manual": "Switched to manual admin delivery.",
        "session_expired": "This action has expired or was already processed.",
        "btn_confirm": "Yes, buy & send",
        "btn_change": "Change email",
        "btn_skip": "Cancel purchase",
        "admin_only": "These commands and Canva session controls are restricted to admins only.",
    },
    "es": {
        "prompt_title": "Confirma tu correo de Canva antes de comprar (${price})",
        "prompt_product": "Producto",
        "prompt_order": "Pedido / Cant.",
        "prompt_price": "Precio",
        "prompt_ask": "Envía primero tu correo de Canva — no se cobrará nada hasta que lo confirmes:",
        "confirm_email": "Correo:",
        "confirm_order": "Pedido:",
        "confirm_q": "¿Es correcto este correo? Se cobrarán <b>${price}</b> y se enviará la invitación automáticamente al confirmar.",
        "invalid_email": "Correo no válido. Envía un correo válido de Canva o escribe <code>/cancel</code>.",
        "resend_email": "Envía el correo correcto de Canva (o escribe <code>/cancel</code>):",
        "queued_title": "¡Comprado e invitación de Canva en cola!",
        "note_online": "Te avisaremos con el enlace en cuanto se envíe.",
        "note_offline": "En cola: se enviará automáticamente cuando el equipo esté en línea.",
        "sent_title": "¡Invitación de Canva enviada!",
        "sent_footer": "Revisa tu correo (y Spam) para aceptar la invitación, o usa el botón directo de abajo.",
        "join_btn": "Aceptar invitación de Canva",
        "failed_title": "No se pudo enviar la invitación automática de Canva",
        "failed_footer": "Se notificó a los administradores para completar la entrega manualmente.",
        "queue_failed": "Pedido registrado, pero no se pudo poner en cola; se notificó a los administradores.",
        "cancelled_no_charge": "Compra cancelada — no se realizó ningún cobro.",
        "switched_manual": "Cambiado a entrega manual por los administradores.",
        "session_expired": "Esta acción ha caducado o ya fue procesada.",
        "btn_confirm": "Sí, comprar y enviar",
        "btn_change": "Cambiar correo",
        "btn_skip": "Cancelar compra",
        "admin_only": "Estos comandos y el control de sesión de Canva son solo para administradores.",
    },
    "ru": {
        "prompt_title": "Подтвердите email Canva перед покупкой (${price})",
        "prompt_product": "Товар",
        "prompt_order": "Заказ / Кол-во",
        "prompt_price": "Цена",
        "prompt_ask": "Сначала отправьте email аккаунта Canva — деньги не спишутся до подтверждения:",
        "confirm_email": "Email:",
        "confirm_order": "Заказ:",
        "confirm_q": "Этот email указан верно? После подтверждения спишется <b>${price}</b> и отправится приглашение.",
        "invalid_email": "Неверный email. Отправьте корректный адрес Canva или напишите <code>/cancel</code>.",
        "resend_email": "Отправьте правильный email Canva (или напишите <code>/cancel</code>):",
        "queued_title": "Покупка оформлена, приглашение Canva в очереди!",
        "note_online": "Мы уведомим вас и отправим ссылку сразу после отправки.",
        "note_offline": "Запрос сохранён в очереди и отправится автоматически, как только компьютер будет онлайн.",
        "sent_title": "Приглашение Canva отправлено!",
        "sent_footer": "Проверьте почту (включая «Спам») или нажмите кнопку ниже для прямого входа.",
        "join_btn": "Принять приглашение Canva",
        "failed_title": "Не удалось отправить приглашение Canva автоматически",
        "failed_footer": "Администраторы уведомлены и завершат доставку вручную.",
        "queue_failed": "Заказ создан, но не удалось поставить в очередь; администраторы уведомлены.",
        "cancelled_no_charge": "Покупка отменена — средства не списаны.",
        "switched_manual": "Заказ переведён на ручную доставку администратором.",
        "session_expired": "Срок действия истёк или действие уже выполнено.",
        "btn_confirm": "Да, купить и отправить",
        "btn_change": "Изменить email",
        "btn_skip": "Отменить покупку",
        "admin_only": "Эти команды и управление сессией Canva доступны только администраторам.",
    },
    "zh": {
        "prompt_title": "购买前请先确认 Canva 邮箱 (${price})",
        "prompt_product": "商品",
        "prompt_order": "订单 / 数量",
        "prompt_price": "价格",
        "prompt_ask": "请先发送您的 Canva 邮箱 — 在您确认之前不会扣款：",
        "confirm_email": "邮箱：",
        "confirm_order": "订单：",
        "confirm_q": "此邮箱是否正确？确认后将扣除 <b>${price}</b> 并自动发送邀请。",
        "invalid_email": "邮箱格式无效。请发送有效的 Canva 邮箱或输入 <code>/cancel</code>。",
        "resend_email": "请发送正确的 Canva 邮箱（或输入 <code>/cancel</code>）：",
        "queued_title": "已购买并加入 Canva 邀请队列！",
        "note_online": "发送完成后我们会第一时间通知您并附上邀请链接。",
        "note_offline": "已进入队列，发送设备上线后将自动为您发送。",
        "sent_title": "Canva 邀请已发送！",
        "sent_footer": "请查看收件箱（及垃圾邮件）接受邀请，或点击下方按钮直接加入。",
        "join_btn": "接受 Canva 邀请",
        "failed_title": "自动发送 Canva 邀请失败",
        "failed_footer": "已通知管理员为您手动完成交付。",
        "queue_failed": "订单已记录但无法自动入队；已通知管理员手动交付。",
        "cancelled_no_charge": "已取消购买 — 未扣除任何费用。",
        "switched_manual": "已切换为管理员手动交付。",
        "session_expired": "此操作已过期或已处理。",
        "btn_confirm": "确认购买并发送",
        "btn_change": "修改邮箱",
        "btn_skip": "取消购买",
        "admin_only": "这些命令及 Canva 会话设置仅限管理员使用。",
    },
    "fr": {
        "prompt_title": "Confirmez l'e-mail Canva avant l'achat (${price})",
        "prompt_product": "Produit",
        "prompt_order": "Commande / Qté",
        "prompt_price": "Prix",
        "prompt_ask": "Envoyez d'abord votre e-mail Canva — rien ne sera débité avant votre confirmation :",
        "confirm_email": "E-mail :",
        "confirm_order": "Commande :",
        "confirm_q": "Cet e-mail est-il correct ? <b>${price}</b> sera débité et l'invitation envoyée après confirmation.",
        "invalid_email": "Adresse e-mail invalide. Envoyez un e-mail Canva valide ou tapez <code>/cancel</code>.",
        "resend_email": "Envoyez le bon e-mail Canva (ou tapez <code>/cancel</code>) :",
        "queued_title": "Achat confirmé et invitation Canva en attente !",
        "note_online": "Vous serez averti avec le lien dès l'envoi.",
        "note_offline": "En attente : l'envoi se fera automatiquement dès que le poste sera en ligne.",
        "sent_title": "Invitation Canva envoyée !",
        "sent_footer": "Vérifiez votre boîte mail (et les spams), ou utilisez le bouton direct ci-dessous.",
        "join_btn": "Accepter l'invitation Canva",
        "failed_title": "Échec de l'invitation automatique Canva",
        "failed_footer": "Les administrateurs ont été avertis pour livrer manuellement.",
        "queue_failed": "Commande enregistrée mais mise en file impossible ; admins avertis.",
        "cancelled_no_charge": "Achat annulé — aucun montant n'a été débité.",
        "switched_manual": "Passé en livraison manuelle par l'administrateur.",
        "session_expired": "Cette action a expiré ou a déjà été traitée.",
        "btn_confirm": "Oui, acheter et envoyer",
        "btn_change": "Modifier l'e-mail",
        "btn_skip": "Annuler l'achat",
        "admin_only": "Ces commandes et la session Canva sont réservées aux administrateurs.",
    },
    "tr": {
        "prompt_title": "Satın almadan önce Canva e-postasını onayla (${price})",
        "prompt_product": "Ürün",
        "prompt_order": "Sipariş / Adet",
        "prompt_price": "Fiyat",
        "prompt_ask": "Önce Canva e-postanızı gönderin — onaylamadan ücret kesilmez:",
        "confirm_email": "E-posta:",
        "confirm_order": "Sipariş:",
        "confirm_q": "Bu e-posta doğru mu? Onayladığınızda <b>${price}</b> kesilir ve davet otomatik gönderilir.",
        "invalid_email": "Geçersiz e-posta. Geçerli bir Canva e-postası gönderin veya <code>/cancel</code> yazın.",
        "resend_email": "Doğru Canva e-postasını gönderin (veya <code>/cancel</code> yazın):",
        "queued_title": "Satın alındı ve Canva daveti sıraya alındı!",
        "note_online": "Gönderildiğinde davet bağlantısıyla bilgilendirileceksiniz.",
        "note_offline": "Sıraya alındı; gönderim cihazı çevrimiçi olduğunda otomatik gönderilecek.",
        "sent_title": "Canva daveti gönderildi!",
        "sent_footer": "Gelen kutunuzu (ve Spam'ı) kontrol edin veya aşağıdaki doğrudan butonu kullanın.",
        "join_btn": "Canva Davetini Kabul Et",
        "failed_title": "Otomatik Canva daveti başarısız oldu",
        "failed_footer": "Yöneticilere manuel teslimat için bilgi verildi.",
        "queue_failed": "Sipariş kaydedildi ancak sıraya alınamadı; yöneticilere bilgi verildi.",
        "cancelled_no_charge": "Satın alma iptal edildi — hiçbir ücret kesilmedi.",
        "switched_manual": "Sipariş manuel yönetici teslimatına alındı.",
        "session_expired": "Bu işlemin süresi doldu veya zaten tamamlandı.",
        "btn_confirm": "Evet, satın al ve gönder",
        "btn_change": "E-postayı değiştir",
        "btn_skip": "Satın almayı iptal et",
        "admin_only": "Bu komutlar ve Canva oturum kontrolleri yalnızca yöneticilere açıktır.",
    },
    "pt": {
        "prompt_title": "Confirme seu e-mail do Canva antes de comprar (${price})",
        "prompt_product": "Produto",
        "prompt_order": "Pedido / Qtd.",
        "prompt_price": "Preço",
        "prompt_ask": "Envie primeiro seu e-mail do Canva — nada será cobrado até você confirmar:",
        "confirm_email": "E-mail:",
        "confirm_order": "Pedido:",
        "confirm_q": "Este e-mail está correto? <b>${price}</b> será cobrado e o convite enviado após confirmar.",
        "invalid_email": "E-mail inválido. Envie um e-mail válido do Canva ou digite <code>/cancel</code>.",
        "resend_email": "Envie o e-mail correto do Canva (ou digite <code>/cancel</code>):",
        "queued_title": "Comprado e convite do Canva na fila!",
        "note_online": "Você será notificado com o link assim que for enviado.",
        "note_offline": "Na fila: será enviado automaticamente quando o computador estiver online.",
        "sent_title": "Convite do Canva enviado!",
        "sent_footer": "Verifique sua caixa de entrada (e Spam), ou use o botão direto abaixo.",
        "join_btn": "Aceitar convite do Canva",
        "failed_title": "Falha no convite automático do Canva",
        "failed_footer": "Os administradores foram notificados para entrega manual.",
        "queue_failed": "Pedido registrado, mas falha ao enfileirar; admins notificados.",
        "cancelled_no_charge": "Compra cancelada — nada foi cobrado.",
        "switched_manual": "Alterado para entrega manual pelo administrador.",
        "session_expired": "Esta ação expirou ou já foi processada.",
        "btn_confirm": "Sim, comprar e enviar",
        "btn_change": "Alterar e-mail",
        "btn_skip": "Cancelar compra",
        "admin_only": "Estes comandos e o controle de sessão do Canva são apenas para administradores.",
    },
    "de": {
        "prompt_title": "Canva-E-Mail vor dem Kauf bestätigen (${price})",
        "prompt_product": "Produkt",
        "prompt_order": "Bestellung / Menge",
        "prompt_price": "Preis",
        "prompt_ask": "Sende zuerst deine Canva-E-Mail — es wird nichts abgebucht, bis du sie bestätigst:",
        "confirm_email": "E-Mail:",
        "confirm_order": "Bestellung:",
        "confirm_q": "Ist diese E-Mail richtig? Nach Bestätigung werden <b>${price}</b> abgebucht und die Einladung gesendet.",
        "invalid_email": "Ungültige E-Mail. Sende eine gültige Canva-E-Mail oder tippe <code>/cancel</code>.",
        "resend_email": "Sende die richtige Canva-E-Mail (oder tippe <code>/cancel</code>):",
        "queued_title": "Gekauft & Canva-Einladung eingereiht!",
        "note_online": "Du wirst mit dem Einladungslink benachrichtigt, sobald sie gesendet wurde.",
        "note_offline": "Eingereiht: wird automatisch gesendet, sobald der Versand-PC online ist.",
        "sent_title": "Canva-Einladung gesendet!",
        "sent_footer": "Prüfe deinen Posteingang (und Spam) oder nutze den direkten Button unten.",
        "join_btn": "Canva-Einladung annehmen",
        "failed_title": "Automatische Canva-Einladung fehlgeschlagen",
        "failed_footer": "Die Admins wurden für die manuelle Zustellung benachrichtigt.",
        "queue_failed": "Bestellung gespeichert, aber Einreihung fehlgeschlagen; Admins wurden informiert.",
        "cancelled_no_charge": "Kauf abgebrochen — es wurde nichts abgebucht.",
        "switched_manual": "Auf manuelle Zustellung durch Admins umgestellt.",
        "session_expired": "Diese Aktion ist abgelaufen oder wurde bereits ausgeführt.",
        "btn_confirm": "Ja, kaufen & senden",
        "btn_change": "E-Mail ändern",
        "btn_skip": "Kauf abbrechen",
        "admin_only": "Diese Befehle und die Canva-Sitzungsverwaltung sind nur für Admins.",
    },
    "id": {
        "prompt_title": "Konfirmasi email Canva sebelum membeli (${price})",
        "prompt_product": "Produk",
        "prompt_order": "Pesanan / Jml",
        "prompt_price": "Harga",
        "prompt_ask": "Kirim email Canva Anda dulu — saldo tidak dipotong sebelum Anda menyetujuinya:",
        "confirm_email": "Email:",
        "confirm_order": "Pesanan:",
        "confirm_q": "Apakah email ini benar? <b>${price}</b> akan dipotong dan undangan dikirim otomatis setelah konfirmasi.",
        "invalid_email": "Email tidak valid. Kirim email Canva yang benar atau ketik <code>/cancel</code>.",
        "resend_email": "Kirim email Canva yang benar (atau ketik <code>/cancel</code>):",
        "queued_title": "Pembelian selesai & undangan Canva masuk antrean!",
        "note_online": "Anda akan diberi tahu beserta tautan undangan setelah terkirim.",
        "note_offline": "Masuk antrean dan akan dikirim otomatis saat PC pengirim online.",
        "sent_title": "Undangan Canva terkirim!",
        "sent_footer": "Periksa kotak masuk (dan Spam), atau gunakan tombol gabung langsung di bawah.",
        "join_btn": "Terima Undangan Canva",
        "failed_title": "Undangan otomatis Canva gagal",
        "failed_footer": "Admin telah diberi tahu untuk menyelesaikan pengiriman secara manual.",
        "queue_failed": "Pesanan tercatat tetapi gagal masuk antrean; admin telah diberi tahu.",
        "cancelled_no_charge": "Pembelian dibatalkan — saldo tidak dipotong.",
        "switched_manual": "Dialihkan ke pengiriman manual oleh admin.",
        "session_expired": "Tindakan ini sudah kedaluwarsa atau telah diproses.",
        "btn_confirm": "Ya, beli & kirim",
        "btn_change": "Ubah email",
        "btn_skip": "Batalkan pembelian",
        "admin_only": "Perintah ini dan pengaturan sesi Canva hanya untuk admin.",
    },
    "hi": {
        "prompt_title": "खरीद से पहले Canva ईमेल की पुष्टि करें (${price})",
        "prompt_product": "उत्पाद",
        "prompt_order": "ऑर्डर / मात्रा",
        "prompt_price": "कीमत",
        "prompt_ask": "पहले अपना Canva ईमेल भेजें — आपकी पुष्टि से पहले कोई पैसा नहीं कटेगा:",
        "confirm_email": "ईमेल:",
        "confirm_order": "ऑर्डर:",
        "confirm_q": "क्या यह ईमेल सही है? पुष्टि के बाद <b>${price}</b> कटेंगे और आमंत्रण भेजा जाएगा।",
        "invalid_email": "अमान्य ईमेल। सही Canva ईमेल भेजें या <code>/cancel</code> लिखें।",
        "resend_email": "सही Canva ईमेल भेजें (या <code>/cancel</code> लिखें):",
        "queued_title": "खरीद पूरी हुई और Canva आमंत्रण कतार में है!",
        "note_online": "भेजते ही आपको लिंक के साथ सूचना मिल जाएगी।",
        "note_offline": "कतार में सुरक्षित: पीसी ऑनलाइन होते ही अपने आप भेज दिया जाएगा।",
        "sent_title": "Canva आमंत्रण भेज दिया गया!",
        "sent_footer": "अपना इनबॉक्स (और स्पैम) जांचें, या नीचे दिए गए बटन से सीधे जुड़ें।",
        "join_btn": "Canva आमंत्रण स्वीकार करें",
        "failed_title": "ऑटोमैटिक Canva आमंत्रण विफल रहा",
        "failed_footer": "मैनुअल डिलीवरी के लिए एडमिन को सूचित कर दिया गया है।",
        "queue_failed": "ऑर्डर दर्ज हो गया पर कतार में नहीं जोड़ा जा सका; एडमिन को सूचित किया गया।",
        "cancelled_no_charge": "खरीद रद्द कर दी गई — कोई शुल्क नहीं कटा।",
        "switched_manual": "ऑर्डर को मैनुअल एडमिन डिलीवरी में बदल दिया गया।",
        "session_expired": "यह कार्रवाई समाप्त हो चुकी है या पहले ही पूरी हो चुकी है।",
        "btn_confirm": "हाँ, खरीदें और भेजें",
        "btn_change": "ईमेल बदलें",
        "btn_skip": "खरीद रद्द करें",
        "admin_only": "ये कमांड और Canva सेशन नियंत्रण केवल एडमिन के लिए हैं।",
    },
    "fa": {
        "prompt_title": "تأیید ایمیل Canva پیش از خرید (${price})",
        "prompt_product": "محصول",
        "prompt_order": "سفارش / تعداد",
        "prompt_price": "قیمت",
        "prompt_ask": "ابتدا ایمیل حساب Canva را بفرستید — تا پیش از تأیید شما مبلغی کسر نمی‌شود:",
        "confirm_email": "ایمیل:",
        "confirm_order": "سفارش:",
        "confirm_q": "آیا این ایمیل صحیح است؟ پس از تأیید <b>${price}</b> کسر شده و دعوت‌نامه ارسال می‌شود.",
        "invalid_email": "ایمیل نامعتبر است. یک ایمیل معتبر Canva بفرستید یا <code>/cancel</code> بنویسید.",
        "resend_email": "ایمیل صحیح Canva را ارسال کنید (یا <code>/cancel</code> بنویسید):",
        "queued_title": "خرید انجام شد و دعوت‌نامه Canva در صف قرار گرفت!",
        "note_online": "به محض ارسال، همراه با لینک به شما اطلاع داده می‌شود.",
        "note_offline": "در صف ذخیره شد و به محض روشن شدن سیستم ارسال‌کننده، خودکار فرستاده می‌شود.",
        "sent_title": "دعوت‌نامه Canva ارسال شد!",
        "sent_footer": "صندوق ایمیل (و هرزنامه) را بررسی کنید یا از دکمه مستقیم زیر استفاده کنید.",
        "join_btn": "پذیرش دعوت Canva",
        "failed_title": "ارسال خودکار دعوت‌نامه Canva ناموفق بود",
        "failed_footer": "برای تحویل دستی به مدیران اطلاع داده شد.",
        "queue_failed": "سفارش ثبت شد ولی افزودن به صف ناموفق بود؛ به مدیران اطلاع داده شد.",
        "cancelled_no_charge": "خرید لغو شد — هیچ مبلغی کسر نشد.",
        "switched_manual": "سفارش به تحویل دستی توسط مدیر منتقل شد.",
        "session_expired": "این درخواست منقضی شده یا قبلاً انجام شده است.",
        "btn_confirm": "بله، خرید و ارسال",
        "btn_change": "تغییر ایمیل",
        "btn_skip": "لغو خرید",
        "admin_only": "این دستورات و مدیریت سشن Canva فقط مخصوص ادمین است.",
    },
    "vi": {
        "prompt_title": "Xác nhận email Canva trước khi mua (${price})",
        "prompt_product": "Sản phẩm",
        "prompt_order": "Đơn / SL",
        "prompt_price": "Giá",
        "prompt_ask": "Gửi email tài khoản Canva trước — chưa trừ tiền cho tới khi bạn xác nhận:",
        "confirm_email": "Email:",
        "confirm_order": "Đơn hàng:",
        "confirm_q": "Email này có đúng không? Sau khi xác nhận sẽ trừ <b>${price}</b> và gửi lời mời tự động.",
        "invalid_email": "Email không hợp lệ. Vui lòng gửi email Canva đúng hoặc nhập <code>/cancel</code>.",
        "resend_email": "Vui lòng gửi lại email Canva chính xác (hoặc nhập <code>/cancel</code>):",
        "queued_title": "Đã mua & xếp hàng lời mời Canva!",
        "note_online": "Bạn sẽ nhận thông báo kèm liên kết ngay khi gửi xong.",
        "note_offline": "Đã vào hàng đợi và sẽ tự động gửi khi máy gửi trực tuyến.",
        "sent_title": "Đã gửi lời mời Canva!",
        "sent_footer": "Kiểm tra hộp thư (và Spam) để chấp nhận, hoặc bấm nút tham gia trực tiếp bên dưới.",
        "join_btn": "Chấp nhận lời mời Canva",
        "failed_title": "Gửi lời mời Canva tự động thất bại",
        "failed_footer": "Quản trị viên đã được thông báo để giao thủ công.",
        "queue_failed": "Đã ghi nhận đơn nhưng không thể xếp hàng; đã báo quản trị viên.",
        "cancelled_no_charge": "Đã hủy mua — không trừ bất kỳ khoản nào.",
        "switched_manual": "Đã chuyển sang giao thủ công bởi quản trị viên.",
        "session_expired": "Thao tác này đã hết hạn hoặc đã được xử lý.",
        "btn_confirm": "Đồng ý, mua & gửi",
        "btn_change": "Đổi email",
        "btn_skip": "Hủy mua",
        "admin_only": "Các lệnh này và quản lý phiên Canva chỉ dành cho quản trị viên.",
    },
}


def normalize_lang(raw: Any, fallback: str = "ar") -> str:
    code = str(raw or "").strip().lower().replace("_", "-")
    if not code:
        return fallback if fallback in SUPPORTED_LANGS else "ar"
    if code in _TEXTS:
        return code
    base = code.split("-", 1)[0]
    if base in _TEXTS:
        return base
    return fallback if fallback in SUPPORTED_LANGS else "en"


def resolve_user_lang(db: Any, uid: int, fallback: str = "ar") -> str:
    """Resolve buyer's full language (`ui_lang` holds all 13 locales; `lang` only ar/en)."""
    fb = normalize_lang(fallback, "ar")
    if db is None or not uid:
        return fb
    try:
        doc = db.users.find_one({"user_id": int(uid)}, {"ui_lang": 1, "lang": 1}) or {}
        chosen = doc.get("ui_lang") or doc.get("lang") or fb
        return normalize_lang(chosen, fb)
    except Exception:
        return fb


def _tr(lang: str, key: str, **fmt: Any) -> str:
    code = normalize_lang(lang, "ar")
    bundle = _TEXTS.get(code) or _TEXTS["en"]
    tpl = bundle.get(key) or _TEXTS["en"].get(key) or key
    return tpl.format(**fmt) if fmt else tpl


def _refresh_emoji_cache(db: Any) -> None:
    now = time.time()
    with _EMOJI_CACHE_LOCK:
        if _EMOJI_CACHE["exp"] > now:
            return
    texts_map: dict[str, str] = {}
    btns_map: dict[str, str] = {}
    if db is not None:
        all_keys: set[str] = set()
        for _, _, keys in _SLOT_DEFAULTS.values():
            all_keys.update(keys)
        try:
            rows = list(
                db.custom_texts.find(
                    {"key": {"$in": list(all_keys)}},
                    {"lang": 1, "key": 1, "value": 1, "emoji_id": 1},
                )
            )
            # Prefer Arabic/English rows cleanly.
            for r in sorted(rows, key=lambda x: 0 if x.get("lang") == "ar" else 1):
                k = str(r.get("key") or "")
                if not k or k in texts_map:
                    continue
                eid = str(r.get("emoji_id") or "").strip()
                if eid.isdigit():
                    texts_map[k] = eid
                    continue
                m = _EMOJI_ID_RE.search(str(r.get("value") or ""))
                if m:
                    texts_map[k] = m.group(1)
        except Exception:
            pass
        try:
            b_rows = list(
                db.custom_buttons.find(
                    {"key": {"$in": ["cg_confirm", "cg_change", "cg_cancel"]}},
                    {"lang": 1, "key": 1, "emoji_id": 1},
                )
            )
            for b in sorted(b_rows, key=lambda x: 0 if x.get("lang") == "ar" else 1):
                k = str(b.get("key") or "")
                eid = str(b.get("emoji_id") or "").strip()
                if k and k not in btns_map and eid.isdigit():
                    btns_map[k] = eid
        except Exception:
            pass
    with _EMOJI_CACHE_LOCK:
        _EMOJI_CACHE["texts"] = texts_map
        _EMOJI_CACHE["buttons"] = btns_map
        _EMOJI_CACHE["exp"] = now + 60.0


def resolve_emoji_id(slot: str, db: Any = None, *, product: Optional[dict[str, Any]] = None) -> str:
    """Resolve a Telegram Premium custom emoji ID from ChatGPT CMS/buttons or verified defaults."""
    if product and slot in ("store", "auto", "product", "canva"):
        prod_eid = str(product.get("custom_emoji_id") or product.get("emoji_id") or "").strip()
        if prod_eid.isdigit():
            return prod_eid
    default_id, _, cms_keys = _SLOT_DEFAULTS.get(slot, ("", "", ()))
    if db is not None:
        _refresh_emoji_cache(db)
        with _EMOJI_CACHE_LOCK:
            texts_map = _EMOJI_CACHE["texts"]
            btns_map = _EMOJI_CACHE["buttons"]
        if slot == "btn_ok" and "cg_confirm" in btns_map:
            return btns_map["cg_confirm"]
        if slot == "support" and "cg_change" in btns_map:
            return btns_map["cg_change"]
        if slot == "cancel" and "cg_cancel" in btns_map:
            return btns_map["cg_cancel"]
        for k in cms_keys:
            if k in texts_map:
                return texts_map[k]
    return default_id


def _tg_emj(slot: str, db: Any = None, *, product: Optional[dict[str, Any]] = None) -> str:
    _, fallback, _ = _SLOT_DEFAULTS.get(slot, ("", "✨", ()))
    eid = resolve_emoji_id(slot, db=db, product=product)
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
    return fallback


def _make_btn(
    label: str,
    *,
    slot: Optional[str] = None,
    db: Any = None,
    style: Optional[str] = None,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
) -> Any:
    """Build a Telegram button with ChatGPT/theme Premium icon when CustomInlineButton is wired."""
    kwargs: dict[str, Any] = {}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    eid = resolve_emoji_id(slot, db=db) if slot else ""
    _, fallback, _ = _SLOT_DEFAULTS.get(slot or "", ("", "", ()))
    if _BUTTON_CLS is not None and eid:
        kwargs["icon_custom_emoji_id"] = eid
        if style:
            kwargs["style"] = style
        try:
            return _BUTTON_CLS(label[:64], **kwargs)
        except Exception:
            kwargs.pop("icon_custom_emoji_id", None)
            kwargs.pop("style", None)
    text = f"{fallback} {label}" if (fallback and not label.startswith(fallback)) else label
    return InlineKeyboardButton(text[:64], **kwargs)


def queue_url() -> str:
    return (os.getenv("CANVA_QUEUE_URL", "").strip() or DEFAULT_CANVA_QUEUE_URL).rstrip("/")


def queue_secret() -> str:
    return os.getenv("CANVA_QUEUE_SECRET", "").strip()


def is_enabled() -> bool:
    return bool(queue_url() and queue_secret())


def _headers() -> dict[str, str]:
    return {
        "X-App-Secret": queue_secret(),
        "Content-Type": "application/json",
    }


def validate_email(raw: str) -> Optional[str]:
    cleaned = str(raw or "").strip().lower()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.match(cleaned):
        return None
    return cleaned


def extract_email(text: str) -> Optional[str]:
    m = _EMAIL_FIND_RE.search(str(text or ""))
    return validate_email(m.group(0)) if m else None


def validate_cookies_json(raw_text: str) -> tuple[bool, int, str]:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return False, 0, f"JSON غير صالح: {exc}"
    items = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return False, 0, "يجب أن يكون الملف مصفوفة كوكيز JSON."
    valid_count = sum(
        1 for c in items if isinstance(c, dict) and c.get("name") and c.get("domain")
    )
    if valid_count == 0:
        return False, 0, "لا توجد عناصر كوكيز صالحة داخل الملف."
    return True, valid_count, ""


def _product_haystack(product: dict[str, Any]) -> str:
    parts = [
        str(product.get(k) or "")
        for k in product.keys()
        if k.startswith(("name_", "desc_"))
        or k in ("id", "_id", "slug", "sku", "code", "product_type", "name", "desc", "title")
    ]
    return " ".join(parts)


def is_canva_invite_product(product: Optional[dict[str, Any]]) -> bool:
    if not isinstance(product, dict):
        return False
    explicit = product.get("canva_auto_invite")
    if explicit is not None:
        return bool(explicit)
    if os.getenv("CANVA_AUTO_DETECT", "1").strip() == "0":
        return False
    haystack = _product_haystack(product)
    if _CANVA_SLOT_EXACT_RE.search(haystack):
        return True
    if not product.get("is_manual"):
        return False
    return bool(_CANVA_HINT_RE.search(haystack))


def find_canva_products(db: Any, limit: int = 20) -> list[dict[str, Any]]:
    """List products currently detected as Canva auto-invite (for /canva admin overview)."""
    if db is None:
        return []
    matched: list[dict[str, Any]] = []
    try:
        for prod in db.products.find({}).limit(300):
            if is_canva_invite_product(prod):
                matched.append(prod)
                if len(matched) >= limit:
                    break
    except Exception:
        return []
    return matched


def _extract_invite_url(results: Any, email: str) -> str:
    if not isinstance(results, list):
        return ""
    target = email.strip().lower()
    for row in results:
        if not isinstance(row, dict):
            continue
        url = str(row.get("invitation_url") or "").strip()
        if not url.startswith(("https://www.canva.com/", "https://canva.com/")):
            continue
        if str(row.get("email") or "").strip().lower() == target or len(results) == 1:
            return url
    return ""


def build_queued_message(
    *,
    db: Any,
    email: str,
    order_id: str,
    lang: str,
    worker_online: bool,
    product_name: str = "",
) -> str:
    lcode = normalize_lang(lang, "ar")
    note = _tr(lcode, "note_online" if worker_online else "note_offline")
    prod_line = f"{_tg_emj('stock', db)} <b>{_tr(lcode, 'prompt_product')}:</b> {html.escape(product_name)}\n" if product_name else ""
    return (
        f"{_tg_emj('pending', db)} <b>{_tr(lcode, 'queued_title')}</b>\n"
        f"<blockquote>"
        f"{prod_line}"
        f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
        f"{_tg_emj('orders', db)} <code>{html.escape(str(order_id))}</code>"
        f"</blockquote>\n"
        f"{_tg_emj('delivery', db)} <i>{html.escape(note)}</i>"
    )


def build_sent_message(
    *,
    db: Any,
    email: str,
    order_id: str,
    product_name: str,
    lang: str,
) -> str:
    lcode = normalize_lang(lang, "ar")
    return (
        f"{_tg_emj('success', db)} <b>{_tr(lcode, 'sent_title')}</b>\n"
        f"<blockquote>"
        f"{_tg_emj('stock', db)} <b>{_tr(lcode, 'prompt_product')}:</b> {html.escape(product_name)}\n"
        f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
        f"{_tg_emj('orders', db)} <code>{html.escape(str(order_id))}</code>"
        f"</blockquote>\n"
        f"{_tg_emj('delivery', db)} <i>{html.escape(_tr(lcode, 'sent_footer'))}</i>"
    )


def build_failed_message(*, db: Any, email: str, order_id: str, lang: str) -> str:
    lcode = normalize_lang(lang, "ar")
    return (
        f"{_tg_emj('warn', db)} <b>{_tr(lcode, 'failed_title')}</b>\n"
        f"<blockquote>"
        f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
        f"{_tg_emj('orders', db)} <code>{html.escape(str(order_id))}</code>"
        f"</blockquote>\n"
        f"<i>{html.escape(_tr(lcode, 'failed_footer'))}</i>"
    )


def enqueue_invite(
    emails: list[str],
    *,
    dry_run: bool = False,
    skip_role_check: bool = False,
    cookies_json: Optional[str] = None,
    timeout: int = 20,
) -> dict[str, Any]:
    if not is_enabled():
        return {"ok": False, "error": "CANVA_QUEUE_URL / CANVA_QUEUE_SECRET not configured"}
    payload: dict[str, Any] = {
        "emails": emails,
        "dry_run": bool(dry_run),
        "skip_role_check": bool(skip_role_check),
    }
    if cookies_json:
        payload["cookies_json"] = cookies_json
    try:
        resp = requests.post(
            f"{queue_url()}/api/invite",
            headers=_headers(),
            json=payload,
            timeout=timeout,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code in (200, 202) and data.get("ok"):
            return data
        return {"ok": False, "error": data.get("error") or f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def upload_cookies(db: Any, raw_cookies_json: str, *, timeout: int = 20) -> dict[str, Any]:
    ok, count, err = validate_cookies_json(raw_cookies_json)
    if not ok:
        return {"ok": False, "error": err}
    if not is_enabled():
        return {"ok": False, "error": "CANVA_QUEUE_URL / CANVA_QUEUE_SECRET not configured"}
    try:
        resp = requests.post(
            f"{queue_url()}/api/cookies",
            headers=_headers(),
            json={"cookies_json": raw_cookies_json},
            timeout=timeout,
        )
        data = resp.json() if resp.content else {}
        if not (200 <= resp.status_code < 300 and data.get("ok")):
            return {"ok": False, "error": data.get("error") or f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    try:
        db.canva_settings.update_one(
            {"_id": "main"},
            {"$set": {"cookies_count": count, "updated_at": int(time.time())}},
            upsert=True,
        )
    except Exception:
        pass
    return {"ok": True, "cookie_count": count, "cookies_updated_at_utc": data.get("cookies_updated_at_utc")}


def fetch_jobs(timeout: int = 20) -> dict[str, Any]:
    if not is_enabled():
        return {"ok": False, "error": "CANVA_QUEUE_URL / CANVA_QUEUE_SECRET not configured"}
    try:
        resp = requests.get(f"{queue_url()}/api/jobs", headers=_headers(), timeout=timeout)
        data = resp.json() if resp.content else {}
        if 200 <= resp.status_code < 300 and data.get("ok"):
            return data
        return {"ok": False, "error": data.get("error") or f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def enqueue_order_invite(
    db: Any,
    *,
    order_id: str,
    buyer_uid: int,
    email: str,
    product_name: str = "Canva",
    lang: str = "ar",
    source: str = "store",
    dry_run: bool = False,
) -> dict[str, Any]:
    valid_email = validate_email(email)
    if not valid_email:
        return {"ok": False, "error": "Invalid email address"}

    resolved_lang = resolve_user_lang(db, buyer_uid, lang)
    res = enqueue_invite([valid_email], dry_run=dry_run)
    if not res.get("ok"):
        return res

    job = res.get("job") or {}
    job_id = str(job.get("id") or "")
    if not job_id:
        return {"ok": False, "error": "Missing job id from queue server"}

    now_ts = int(time.time())
    try:
        db.canva_invite_jobs.update_one(
            {"_id": job_id},
            {
                "$set": {
                    "order_id": str(order_id),
                    "user_id": int(buyer_uid),
                    "email": valid_email,
                    "product_name": str(product_name or "Canva")[:120],
                    "lang": resolved_lang,
                    "source": source,
                    "dry_run": bool(dry_run),
                    "status": "pending",
                    "notified": False,
                    "created_at": now_ts,
                }
            },
            upsert=True,
        )
    except Exception:
        pass

    try:
        db.orders.update_one(
            {"order_id": str(order_id)},
            {"$set": {"buyer_email": valid_email, "canva_job_id": job_id, "canva_status": "queued"}},
        )
    except Exception:
        pass

    return {
        "ok": True,
        "job_id": job_id,
        "email": valid_email,
        "lang": resolved_lang,
        "worker_online": bool(res.get("worker_online")),
    }


def poll_pending_jobs(
    db: Any,
    bot: Any,
    notify_admins: Callable[..., Any],
    logger: Any,
) -> int:
    """Check Render queue for completed/failed Canva invite jobs and notify buyers + admins."""
    if not is_enabled():
        return 0
    try:
        pending_docs = list(
            db.canva_invite_jobs.find({"notified": False, "status": {"$in": ["pending", "processing"]}}).limit(50)
        )
    except Exception as exc:
        logger.debug("Canva pending query failed: %s", exc)
        return 0

    if not pending_docs:
        return 0

    remote = fetch_jobs(timeout=15)
    if not remote.get("ok"):
        logger.debug("Canva queue poll failed: %s", remote.get("error"))
        return 0

    jobs_by_id = {str(j.get("id")): j for j in (remote.get("jobs") or []) if j.get("id")}
    updated_count = 0

    for doc in pending_docs:
        jid = str(doc["_id"])
        rj = jobs_by_id.get(jid)
        if not rj:
            continue
        r_status = str(rj.get("status") or "")
        if r_status == "processing" and doc.get("status") != "processing":
            db.canva_invite_jobs.update_one({"_id": jid}, {"$set": {"status": "processing"}})
            continue
        if r_status not in ("completed", "failed"):
            continue

        err_text = str(rj.get("error") or "")
        results = rj.get("results") or []
        mark = db.canva_invite_jobs.find_one_and_update(
            {"_id": jid, "notified": False},
            {
                "$set": {
                    "status": r_status,
                    "notified": True,
                    "error": err_text or None,
                    "results": results,
                    "finished_at": int(time.time()),
                }
            },
        )
        if mark is None:
            continue

        updated_count += 1
        buyer_uid = int(doc.get("user_id") or 0)
        order_id = str(doc.get("order_id") or "")
        email = str(doc.get("email") or "")
        lang = resolve_user_lang(db, buyer_uid, str(doc.get("lang") or "ar"))
        dry_run = bool(doc.get("dry_run"))
        prod_name = str(doc.get("product_name") or "Canva")
        invite_url = _extract_invite_url(results, email)

        try:
            db.orders.update_one(
                {"order_id": order_id},
                {
                    "$set": {
                        "canva_status": r_status,
                        "canva_error": err_text or None,
                        **({"canva_invite_url": invite_url} if invite_url else {}),
                    }
                },
            )
        except Exception:
            pass

        if r_status == "completed":
            if buyer_uid > 0 and not dry_run:
                msg = build_sent_message(
                    db=db,
                    email=email,
                    order_id=order_id,
                    product_name=prod_name,
                    lang=lang,
                )
                markup = None
                if invite_url:
                    markup = InlineKeyboardMarkup()
                    markup.add(
                        _make_btn(
                            _tr(lang, "join_btn"),
                            slot="copy",
                            db=db,
                            style="success",
                            url=invite_url,
                        )
                    )
                try:
                    bot.send_message(buyer_uid, msg, parse_mode="HTML", reply_markup=markup)
                except Exception:
                    pass
            try:
                tag = "تجربة dry-run" if dry_run else "تلقائي"
                notify_admins(
                    f"{_tg_emj('success', db)} <b>Canva ({tag}) — تم الإرسال</b>\n"
                    f"<blockquote>"
                    f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
                    f"{_tg_emj('orders', db)} <code>{html.escape(order_id)}</code> | "
                    f"{_tg_emj('api', db)} <code>{html.escape(jid)}</code>"
                    f"</blockquote>"
                )
            except Exception:
                pass
        else:
            if buyer_uid > 0 and not dry_run:
                msg = build_failed_message(db=db, email=email, order_id=order_id, lang=lang)
                try:
                    bot.send_message(buyer_uid, msg, parse_mode="HTML")
                except Exception:
                    pass
            try:
                notify_admins(
                    f"{_tg_emj('warn', db)} <b>Canva Auto-Invite — فشل</b>\n"
                    f"<blockquote>"
                    f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
                    f"{_tg_emj('orders', db)} <code>{html.escape(order_id)}</code> | "
                    f"{_tg_emj('api', db)} <code>{html.escape(jid)}</code>"
                    f"</blockquote>\n"
                    f"<code>{html.escape(err_text[:300])}</code>"
                )
            except Exception:
                pass

    return updated_count


def ping_keepalive(logger: Optional[Any] = None, timeout: int = 15) -> bool:
    """Ping Render /healthz once so the free-tier service stays awake."""
    url = queue_url()
    if not url:
        return False
    try:
        resp = requests.get(f"{url}/healthz", timeout=timeout)
        return 200 <= resp.status_code < 400
    except Exception as exc:
        if logger is not None:
            logger.debug("Canva keepalive ping failed: %s", exc)
        return False


def start_poller_thread(db: Any, bot: Any, notify_admins: Callable[..., Any], logger: Any) -> None:
    def _loop() -> None:
        interval = max(10, int(os.getenv("CANVA_POLL_SECONDS", "15") or 15))
        while True:
            try:
                poll_pending_jobs(db, bot, notify_admins, logger)
            except Exception as exc:
                logger.debug("Canva poller loop error: %s", exc)
            time.sleep(interval)

    def _keepalive_loop() -> None:
        interval = max(30, int(os.getenv("CANVA_KEEPALIVE_SECONDS", "60") or 60))
        while True:
            ping_keepalive(logger=logger)
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="canva-invite-poller").start()
    if os.getenv("CANVA_KEEPALIVE_ENABLED", "1").strip() != "0":
        threading.Thread(target=_keepalive_loop, daemon=True, name="canva-render-keepalive").start()


def _skip_markup(buyer_uid: int, order_id: str, lang: str, db: Any) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    markup.add(
        _make_btn(
            _tr(lang, "btn_skip"),
            slot="cancel",
            db=db,
            style="danger",
            callback_data=f"canva_skip_{buyer_uid}_{order_id}",
        )
    )
    return markup


def _confirm_markup(buyer_uid: int, order_id: str, lang: str, db: Any) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        _make_btn(
            _tr(lang, "btn_confirm"),
            slot="btn_ok",
            db=db,
            style="success",
            callback_data=f"canva_ok_{buyer_uid}_{order_id}",
        ),
        _make_btn(
            _tr(lang, "btn_change"),
            slot="support",
            db=db,
            style="primary",
            callback_data=f"canva_chg_{buyer_uid}_{order_id}",
        ),
    )
    markup.add(
        _make_btn(
            _tr(lang, "btn_skip"),
            slot="cancel",
            db=db,
            style="danger",
            callback_data=f"canva_skip_{buyer_uid}_{order_id}",
        )
    )
    return markup


def _dispatch_buyer_invite(
    *,
    bot: Any,
    db: Any,
    notify_admins: Callable[..., Any],
    buyer_uid: int,
    pending: dict[str, Any],
    email: str,
) -> None:
    lang = resolve_user_lang(db, buyer_uid, pending.get("lang") or "ar")
    res = enqueue_order_invite(
        db,
        order_id=pending["order_id"],
        buyer_uid=buyer_uid,
        email=email,
        product_name=pending["product_name"],
        lang=lang,
        source="bot",
    )
    if res.get("ok"):
        bot.send_message(
            buyer_uid,
            build_queued_message(
                db=db,
                email=email,
                order_id=pending["order_id"],
                lang=lang,
                worker_online=bool(res.get("worker_online")),
                product_name=pending["product_name"],
            ),
            parse_mode="HTML",
        )
        try:
            notify_admins(
                f"{_tg_emj('email', db)} <b>Canva Auto-Invite — طابور جديد</b>\n"
                f"<blockquote>"
                f"{_tg_emj('profile', db)} <code>{buyer_uid}</code> | "
                f"{_tg_emj('orders', db)} <code>{html.escape(pending['order_id'])}</code>\n"
                f"{_tg_emj('email', db)} <code>{html.escape(email)}</code> | "
                f"{_tg_emj('api', db)} <code>{html.escape(res['job_id'])}</code>"
                f"</blockquote>"
            )
        except Exception:
            pass
    else:
        bot.send_message(
            buyer_uid,
            f"{_tg_emj('warn', db)} {html.escape(_tr(lang, 'queue_failed'))}",
            parse_mode="HTML",
        )
        try:
            notify_admins(
                f"{_tg_emj('warn', db)} <b>Canva Auto-Invite — تعذّر الإدراج في الطابور</b>\n"
                f"<blockquote>"
                f"{_tg_emj('orders', db)} <code>{html.escape(pending['order_id'])}</code> | "
                f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>"
                f"</blockquote>\n"
                f"<code>{html.escape(str(res.get('error', '')))}</code>"
            )
        except Exception:
            pass


def start_prepurchase_email_flow(
    bot: Any,
    *,
    buyer_uid: int,
    pid: str,
    qty: int,
    product_name: str,
    lang: str,
    total_price: float,
    db: Any,
    notify_admins: Callable[..., Any],
    product: Optional[dict[str, Any]] = None,
) -> str:
    """Collect and confirm buyer's Canva email BEFORE charging balance or creating an order."""
    import secrets as _secrets

    lcode = resolve_user_lang(db, buyer_uid, lang)
    session_id = "CV" + _secrets.token_hex(6)
    with _PENDING_LOCK:
        _PENDING_BUYERS[buyer_uid] = {
            "order_id": session_id,
            "pre_purchase": True,
            "pid": str(pid),
            "qty": int(qty),
            "product_name": str(product_name or "Canva"),
            "lang": lcode,
            "bot_lang": str(lang or "ar"),
            "total_price": float(total_price),
            "email": "",
            "created_at": int(time.time()),
        }

    prompt_txt = (
        f"{_tg_emj('prompt_ok', db)} <b>{_tr(lcode, 'prompt_title', price=f'{total_price:.2f}')}</b>\n"
        f"<blockquote>"
        f"{_tg_emj('canva', db, product=product)} <b>{_tr(lcode, 'prompt_product')}:</b> {html.escape(str(product_name or 'Canva'))}\n"
        f"{_tg_emj('stock', db)} <b>{_tr(lcode, 'prompt_order')}:</b> ×{int(qty)} · <b>${total_price:.2f}</b>"
        f"</blockquote>\n"
        f"{_tg_emj('email_ask', db)} <b>{_tr(lcode, 'prompt_ask')}</b>"
    )
    msg = bot.send_message(
        buyer_uid,
        prompt_txt,
        parse_mode="HTML",
        reply_markup=_skip_markup(buyer_uid, session_id, lcode, db),
    )
    bot.register_next_step_handler(msg, _handle_buyer_email_step, bot, db, notify_admins, buyer_uid, session_id)
    return session_id


def prompt_buyer_email(
    bot: Any,
    *,
    buyer_uid: int,
    order_id: str,
    product_name: str,
    lang: str,
    total_price: float,
    db: Any,
    notify_admins: Callable[..., Any],
    product: Optional[dict[str, Any]] = None,
) -> None:
    lcode = resolve_user_lang(db, buyer_uid, lang)
    oid = str(order_id)
    with _PENDING_LOCK:
        _PENDING_BUYERS[buyer_uid] = {
            "order_id": oid,
            "pre_purchase": False,
            "product_name": str(product_name or "Canva"),
            "lang": lcode,
            "total_price": float(total_price),
            "email": "",
            "created_at": int(time.time()),
        }

    prompt_txt = (
        f"{_tg_emj('prompt_ok', db)} <b>{_tr(lcode, 'prompt_title', price=f'{total_price:.2f}')}</b>\n"
        f"<blockquote>"
        f"{_tg_emj('canva', db, product=product)} <b>{_tr(lcode, 'prompt_product')}:</b> {html.escape(str(product_name or 'Canva'))}\n"
        f"{_tg_emj('orders', db)} <b>{_tr(lcode, 'prompt_order')}:</b> <code>{html.escape(oid)}</code>"
        f"</blockquote>\n"
        f"{_tg_emj('email_ask', db)} <b>{_tr(lcode, 'prompt_ask')}</b>"
    )
    msg = bot.send_message(
        buyer_uid,
        prompt_txt,
        parse_mode="HTML",
        reply_markup=_skip_markup(buyer_uid, oid, lcode, db),
    )
    bot.register_next_step_handler(msg, _handle_buyer_email_step, bot, db, notify_admins, buyer_uid, oid)


def _is_expired(pending: dict[str, Any]) -> bool:
    created = int(pending.get("created_at") or 0)
    return created > 0 and (int(time.time()) - created) > _SESSION_TTL_SECONDS


def _handle_buyer_email_step(
    message: Any,
    bot: Any,
    db: Any,
    notify_admins: Callable[..., Any],
    buyer_uid: int,
    expected_order_id: str,
) -> None:
    sender = getattr(message, "from_user", None)
    if sender is None or int(sender.id) != int(buyer_uid):
        return
    raw = (getattr(message, "text", None) or "").strip()
    with _PENDING_LOCK:
        pending = _PENDING_BUYERS.get(buyer_uid)
    if not pending or pending.get("order_id") != expected_order_id:
        return
    lcode = resolve_user_lang(db, buyer_uid, pending.get("lang") or "ar")
    if _is_expired(pending):
        with _PENDING_LOCK:
            _PENDING_BUYERS.pop(buyer_uid, None)
        bot.send_message(buyer_uid, f"{_tg_emj('cancel', db)} {html.escape(_tr(lcode, 'session_expired'))}", parse_mode="HTML")
        return
    if raw.lower() in ("/cancel", "cancel", "الغاء", "إلغاء"):
        with _PENDING_LOCK:
            _PENDING_BUYERS.pop(buyer_uid, None)
        cancel_key = "cancelled_no_charge" if pending.get("pre_purchase") else "switched_manual"
        bot.send_message(
            buyer_uid,
            f"{_tg_emj('cancel' if pending.get('pre_purchase') else 'delivery', db)} {html.escape(_tr(lcode, cancel_key))}",
            parse_mode="HTML",
        )
        return

    email = validate_email(raw)
    if not email:
        msg = bot.send_message(
            buyer_uid,
            f"{_tg_emj('cancel', db)} {_tr(lcode, 'invalid_email')}",
            parse_mode="HTML",
            reply_markup=_skip_markup(buyer_uid, expected_order_id, lcode, db),
        )
        bot.register_next_step_handler(msg, _handle_buyer_email_step, bot, db, notify_admins, buyer_uid, expected_order_id)
        return

    with _PENDING_LOCK:
        current = _PENDING_BUYERS.get(buyer_uid)
        if not current or current.get("order_id") != expected_order_id:
            return
        current["email"] = email
        current["lang"] = lcode
        price_val = float(current.get("total_price") or 0.0)
        is_pre = bool(current.get("pre_purchase"))

    confirm_q = _tr(lcode, "confirm_q", price=f"{price_val:.2f}")
    ord_line = "" if is_pre else f"{_tg_emj('orders', db)} <b>{_tr(lcode, 'confirm_order')}</b> <code>{html.escape(expected_order_id)}</code>\n"
    confirm_txt = (
        f"{_tg_emj('email', db)} <b>{_tr(lcode, 'confirm_email')}</b> <code>{html.escape(email)}</code>\n"
        f"{ord_line}\n"
        f"{confirm_q}"
    )
    bot.send_message(
        buyer_uid,
        confirm_txt,
        parse_mode="HTML",
        reply_markup=_confirm_markup(buyer_uid, expected_order_id, lcode, db),
    )


def _parse_order_cb(data: str, prefix: str) -> Optional[tuple[int, str]]:
    if not data.startswith(prefix):
        return None
    rest = data[len(prefix) :]
    uid_s, sep, oid = rest.partition("_")
    if not uid_s.isdigit():
        return None
    return int(uid_s), oid if sep else ""


def register_handlers(
    *,
    bot: Any,
    db: Any,
    is_admin_check: Callable[[int], bool],
    admin_private_chat: Callable[[int, Any], bool],
    notify_admins: Callable[..., Any],
    find_product: Callable[[Any], Optional[dict[str, Any]]],
    logger: Any,
) -> None:
    def _is_priv_admin(obj: Any) -> bool:
        user = getattr(obj, "from_user", None)
        if user is None:
            return False
        uid = int(user.id)
        chat = getattr(obj, "chat", None)
        if chat is None:
            msg_obj = getattr(obj, "message", None)
            chat = getattr(msg_obj, "chat", None) if msg_obj is not None else None
        try:
            return bool(is_admin_check(uid) and admin_private_chat(uid, chat))
        except Exception:
            return False

    def _reject_non_admin(message: Any, action_label: str) -> None:
        user = getattr(message, "from_user", None)
        uid = int(user.id) if user is not None else 0
        chat = getattr(message, "chat", None)
        chat_type = getattr(chat, "type", "private")
        logger.warning("Unauthorized Canva admin command '%s' blocked for uid=%s chat_type=%s", action_label, uid, chat_type)
        # Only reply in private chat to avoid spamming groups.
        if chat is None or getattr(chat, "id", None) == uid:
            lcode = resolve_user_lang(db, uid, "ar")
            try:
                bot.reply_to(
                    message,
                    f"{_tg_emj('lock', db)} {html.escape(_tr(lcode, 'admin_only'))}",
                    parse_mode="HTML",
                )
            except Exception:
                pass

    @bot.callback_query_handler(func=lambda call: (call.data or "").startswith("canva_ok_"))
    def _canva_ok_cb(call: Any) -> None:
        parsed = _parse_order_cb(call.data or "", "canva_ok_")
        if not parsed:
            bot.answer_callback_query(call.id, "Invalid request", show_alert=True)
            return
        buyer_uid, oid = parsed
        if int(call.from_user.id) != buyer_uid:
            bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
            return
        with _PENDING_LOCK:
            pending = _PENDING_BUYERS.get(buyer_uid)
            if (
                not pending
                or (oid and pending.get("order_id") != oid)
                or not pending.get("email")
                or _is_expired(pending)
            ):
                if pending and _is_expired(pending):
                    _PENDING_BUYERS.pop(buyer_uid, None)
                lcode = resolve_user_lang(db, buyer_uid, "ar")
                bot.answer_callback_query(call.id, _tr(lcode, "session_expired"), show_alert=True)
                return
            _PENDING_BUYERS.pop(buyer_uid, None)
            email = str(pending["email"])
        try:
            bot.clear_step_handler_by_chat_id(buyer_uid)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "OK")
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        if pending.get("pre_purchase"):
            if _DO_PURCHASE_FN is None:
                lcode = resolve_user_lang(db, buyer_uid, pending.get("lang") or "ar")
                bot.send_message(
                    buyer_uid,
                    f"{_tg_emj('warn', db)} {html.escape(_tr(lcode, 'session_expired'))}",
                    parse_mode="HTML",
                )
                return
            _DO_PURCHASE_FN(
                buyer_uid,
                str(pending["pid"]),
                int(pending["qty"]),
                str(pending.get("bot_lang") or "ar"),
                pre_confirmed_email=email,
            )
            return
        _dispatch_buyer_invite(
            bot=bot,
            db=db,
            notify_admins=notify_admins,
            buyer_uid=buyer_uid,
            pending=pending,
            email=email,
        )

    @bot.callback_query_handler(func=lambda call: (call.data or "").startswith("canva_chg_"))
    def _canva_chg_cb(call: Any) -> None:
        parsed = _parse_order_cb(call.data or "", "canva_chg_")
        if not parsed:
            bot.answer_callback_query(call.id, "Invalid request", show_alert=True)
            return
        buyer_uid, oid = parsed
        if int(call.from_user.id) != buyer_uid:
            bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
            return
        with _PENDING_LOCK:
            pending = _PENDING_BUYERS.get(buyer_uid)
            if not pending or (oid and pending.get("order_id") != oid) or _is_expired(pending):
                if pending and _is_expired(pending):
                    _PENDING_BUYERS.pop(buyer_uid, None)
                lcode = resolve_user_lang(db, buyer_uid, "ar")
                bot.answer_callback_query(call.id, _tr(lcode, "session_expired"), show_alert=True)
                return
            pending["email"] = ""
            eff_oid = str(pending["order_id"])
            lcode = resolve_user_lang(db, buyer_uid, pending.get("lang") or "ar")
        bot.answer_callback_query(call.id, "OK")
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        msg = bot.send_message(
            buyer_uid,
            f"{_tg_emj('support', db)} {_tr(lcode, 'resend_email')}",
            parse_mode="HTML",
            reply_markup=_skip_markup(buyer_uid, eff_oid, lcode, db),
        )
        bot.register_next_step_handler(msg, _handle_buyer_email_step, bot, db, notify_admins, buyer_uid, eff_oid)

    @bot.callback_query_handler(func=lambda call: (call.data or "").startswith("canva_skip_"))
    def _canva_skip_cb(call: Any) -> None:
        parsed = _parse_order_cb(call.data or "", "canva_skip_")
        if not parsed:
            bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
            return
        buyer_uid, oid = parsed
        if int(call.from_user.id) != buyer_uid:
            bot.answer_callback_query(call.id, "Unauthorized", show_alert=True)
            return
        with _PENDING_LOCK:
            pending = _PENDING_BUYERS.get(buyer_uid)
            if pending and (not oid or pending.get("order_id") == oid):
                _PENDING_BUYERS.pop(buyer_uid, None)
            else:
                pending = None
        try:
            bot.clear_step_handler_by_chat_id(buyer_uid)
        except Exception:
            pass
        try:
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "OK")
        if pending:
            lcode = resolve_user_lang(db, buyer_uid, pending.get("lang") or "ar")
            is_pre = bool(pending.get("pre_purchase"))
            key = "cancelled_no_charge" if is_pre else "switched_manual"
            bot.send_message(
                buyer_uid,
                f"{_tg_emj('cancel' if is_pre else 'delivery', db)} {html.escape(_tr(lcode, key))}",
                parse_mode="HTML",
            )

    @bot.message_handler(commands=["canva"])
    def _canva_status_cmd(message: Any) -> None:
        if not _is_priv_admin(message):
            _reject_non_admin(message, "/canva")
            return
        if not is_enabled():
            bot.reply_to(
                message,
                f"{_tg_emj('warn', db)} الربط غير مفعّل بعد. أضف <code>CANVA_QUEUE_URL</code> و<code>CANVA_QUEUE_SECRET</code> في متغيرات البيئة.",
                parse_mode="HTML",
            )
            return
        data = fetch_jobs()
        if not data.get("ok"):
            bot.reply_to(
                message,
                f"{_tg_emj('cancel', db)} تعذّر الاتصال بطابور Render:\n<code>{html.escape(str(data.get('error')))}</code>",
                parse_mode="HTML",
            )
            return
        online = f"{_tg_emj('success', db)} متصل" if data.get("worker_online") else f"{_tg_emj('pending', db)} متوقف / بانتظار التشغيل"
        ck = f"{_tg_emj('success', db)} محفوظة" if data.get("has_saved_cookies") else f"{_tg_emj('warn', db)} يستخدم كوكيز الجهاز"
        jobs = data.get("jobs") or []
        matched_prods = find_canva_products(db)
        prod_summary = (
            ", ".join(
                f"<code>{html.escape(str(mp.get('id') or mp.get('name_en') or mp.get('name_ar') or '?'))}</code>"
                for mp in matched_prods[:8]
            )
            if matched_prods
            else "<i>لا يوجد منتج مطابق حالياً</i>"
        )
        lines = [
            f"{_tg_emj('auto', db)} <b>حالة ربط دعوات كانفا التلقائية</b>",
            f"<blockquote>"
            f"{_tg_emj('refresh', db)} الجهاز المنفّذ: {online} (<code>{html.escape(str(data.get('worker_name') or '-'))}</code>)\n"
            f"{_tg_emj('lock', db)} الكوكيز/الجلسة على Render: {ck}\n"
            f"{_tg_emj('orders', db)} عدد الطلبات الأخيرة: <b>{len(jobs)}</b>\n"
            f"{_tg_emj('stock', db)} المنتجات المربوطة تلقائياً: {prod_summary}\n"
            f"{_tg_emj('lang', db)} اللغات المدعومة: <b>{len(SUPPORTED_LANGS)}</b>"
            f"</blockquote>",
            f"{_tg_emj('admin', db)} <b>أوامر الأدمن فقط:</b>",
            "• <code>/canva_cookies</code> أو <code>/canva_session</code> (تحديث جلسة كانفا)",
            "• <code>/canva_test email@school.edu</code> (تجربة dry-run)",
            "• <code>/canva_send email@school.edu</code> (إرسال فعلي)",
            "• <code>/canva_toggle &lt;product_id&gt;</code> (تفعيل/إيقاف الإرسال التلقائي لمنتج)",
        ]
        bot.reply_to(message, "\n".join(lines), parse_mode="HTML")

    @bot.message_handler(commands=["canva_cookies", "canva_session", "canva_season"])
    def _canva_cookies_cmd(message: Any) -> None:
        if not _is_priv_admin(message):
            _reject_non_admin(message, "/canva_cookies")
            return
        admin_uid = int(message.from_user.id)
        replied = getattr(message, "reply_to_message", None)
        if replied and getattr(replied, "document", None):
            try:
                finfo = bot.get_file(replied.document.file_id)
                raw_bytes = bot.download_file(finfo.file_path)
                raw_text = raw_bytes.decode("utf-8")
            except Exception as exc:
                bot.reply_to(message, f"{_tg_emj('cancel', db)} تعذّر تحميل الملف: {html.escape(str(exc))}", parse_mode="HTML")
                return
            res = upload_cookies(db, raw_text)
            if res.get("ok"):
                bot.reply_to(message, f"{_tg_emj('success', db)} تم تحديث جلسة/كوكيز كانفا بنجاح (<b>{res['cookie_count']}</b> كوكي).", parse_mode="HTML")
            else:
                bot.reply_to(message, f"{_tg_emj('cancel', db)} فشل التحديث: <code>{html.escape(str(res.get('error')))}</code>", parse_mode="HTML")
            return

        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip().startswith(("[", "{")):
            res = upload_cookies(db, parts[1].strip())
            if res.get("ok"):
                bot.reply_to(message, f"{_tg_emj('success', db)} تم تحديث جلسة/كوكيز كانفا بنجاح (<b>{res['cookie_count']}</b> كوكي).", parse_mode="HTML")
            else:
                bot.reply_to(message, f"{_tg_emj('cancel', db)} فشل التحديث: <code>{html.escape(str(res.get('error')))}</code>", parse_mode="HTML")
            return

        msg = bot.reply_to(
            message,
            f"{_tg_emj('lock', db)} أرسل ملف <code>canva_cookies.json</code> الآن أو الصق محتوى JSON (أو <code>/cancel</code>):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, _admin_cookies_step, bot, db, admin_uid)

    def _admin_cookies_step(msg: Any, _bot: Any, _db: Any, expected_admin_uid: int) -> None:
        if not _is_priv_admin(msg) or int(msg.from_user.id) != int(expected_admin_uid):
            _reject_non_admin(msg, "canva_cookies_step")
            return
        if getattr(msg, "document", None):
            try:
                finfo = _bot.get_file(msg.document.file_id)
                raw_text = _bot.download_file(finfo.file_path).decode("utf-8")
            except Exception as exc:
                _bot.reply_to(msg, f"{_tg_emj('cancel', _db)} تعذّر قراءة الملف: {html.escape(str(exc))}", parse_mode="HTML")
                return
        else:
            raw_text = (getattr(msg, "text", None) or "").strip()
        if raw_text.lower() in ("/cancel", "cancel", "إلغاء", "الغاء"):
            _bot.reply_to(msg, f"{_tg_emj('delivery', _db)} تم الإلغاء.", parse_mode="HTML")
            return
        res = upload_cookies(_db, raw_text)
        if res.get("ok"):
            _bot.reply_to(msg, f"{_tg_emj('success', _db)} تم تحديث جلسة/كوكيز كانفا بنجاح (<b>{res['cookie_count']}</b> كوكي).", parse_mode="HTML")
        else:
            _bot.reply_to(msg, f"{_tg_emj('cancel', _db)} فشل التحديث: <code>{html.escape(str(res.get('error')))}</code>", parse_mode="HTML")

    @bot.message_handler(commands=["canva_test", "canva_send"])
    def _canva_manual_send_cmd(message: Any) -> None:
        if not _is_priv_admin(message):
            _reject_non_admin(message, (message.text or "/canva_send").split()[0])
            return
        if not is_enabled():
            bot.reply_to(
                message,
                f"{_tg_emj('warn', db)} الربط غير مفعّل بعد. أضف <code>CANVA_QUEUE_URL</code> و<code>CANVA_QUEUE_SECRET</code> في متغيرات البيئة.",
                parse_mode="HTML",
            )
            return
        parts = (message.text or "").split(maxsplit=1)
        is_dry = parts[0].lower().split("@")[0] == "/canva_test"
        if len(parts) < 2:
            bot.reply_to(message, f"{_tg_emj('email', db)} الاستخدام: <code>{html.escape(parts[0])} email@school.edu</code>", parse_mode="HTML")
            return
        email = validate_email(parts[1])
        if not email:
            bot.reply_to(message, f"{_tg_emj('cancel', db)} بريد إلكتروني غير صالح.", parse_mode="HTML")
            return
        res = enqueue_invite([email], dry_run=is_dry)
        if res.get("ok"):
            jid = (res.get("job") or {}).get("id", "")
            label = "تجربة dry-run" if is_dry else "دعوة كانفا"
            bot.reply_to(
                message,
                f"{_tg_emj('pending', db)} <b>تمت جدولة {label}</b>\n"
                f"<blockquote>"
                f"{_tg_emj('email', db)} <code>{html.escape(email)}</code>\n"
                f"{_tg_emj('api', db)} Job: <code>{html.escape(str(jid))}</code>"
                f"</blockquote>",
                parse_mode="HTML",
            )
        else:
            bot.reply_to(message, f"{_tg_emj('cancel', db)} فشل: <code>{html.escape(str(res.get('error')))}</code>", parse_mode="HTML")

    @bot.message_handler(commands=["canva_toggle"])
    def _canva_toggle_cmd(message: Any) -> None:
        if not _is_priv_admin(message):
            _reject_non_admin(message, "/canva_toggle")
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2:
            bot.reply_to(message, f"{_tg_emj('stock', db)} الاستخدام: <code>/canva_toggle &lt;product_id&gt;</code>", parse_mode="HTML")
            return
        prod = find_product(parts[1].strip())
        if not prod:
            bot.reply_to(message, f"{_tg_emj('cancel', db)} المنتج غير موجود.", parse_mode="HTML")
            return
        new_val = not is_canva_invite_product(prod)
        db.products.update_one(
            {"_id": prod["_id"]},
            {"$set": {"canva_auto_invite": new_val, **({"requires_email": True} if new_val else {})}},
        )
        name = html.escape(str(prod.get("name_ar") or prod.get("name_en") or prod.get("id")))
        state = f"{_tg_emj('success', db)} <b>مفعّل</b>" if new_val else f"{_tg_emj('cancel', db)} <b>موقوف</b>"
        bot.reply_to(
            message,
            f"{_tg_emj('stock', db, product=prod)} المنتج <b>{name}</b>: الإرسال التلقائي لدعوات كانفا الآن {state}.",
            parse_mode="HTML",
        )


def install(ns: dict[str, Any]):
    """Standard lara_core plugin entrypoint called by bot.py."""
    global _BUTTON_CLS, _DO_PURCHASE_FN
    _BUTTON_CLS = ns.get("CustomInlineButton")
    _DO_PURCHASE_FN = ns.get("_do_purchase")
    register_handlers(
        bot=ns["bot"],
        db=ns["db"],
        is_admin_check=ns["_is_admin_check"],
        admin_private_chat=ns["_admin_private_chat"],
        notify_admins=ns["notify_admins"],
        find_product=ns["find_product"],
        logger=ns["logger"],
    )
    return sys.modules[__name__]
