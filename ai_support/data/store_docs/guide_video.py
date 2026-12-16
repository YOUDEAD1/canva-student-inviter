"""🎬 فيديو شرح استخدام الموقع — بكل لغات البوت.

• زر «شرح استخدام الموقع» آخر زر في /start: البوت يعرف لغة الزبون ويرسل له الفيديو بلغته.
• رابط عميق t.me/<bot>?start=guide_xx (لأزرار القناة): يرسل الفيديو باللغة xx مباشرة.
• لوحة الأدمن «🎬 منشور شرح الموقع»: نص عربي يعدّله الأدمن (تنسيق + إيموجي Premium)،
  وعند الحفظ يترجمه لكل اللغات، ويعطيه رسالة لكل لغة تحتها أزرار اللغات (بالإنجليزي) جاهزة للتحويل للقناة.
• رفع الفيديوهات: الأدمن يرسلها للبوت مرة وحدة (اسم الملف guide_xx.mp4 أو كود اللغة بالتعليق).

خفيف على الذاكرة: الفيديو ما ينزل للسيرفر أبداً — نخزّن file_id فقط ونرسله منه، والترجمات تنحفظ بقاعدة البيانات.
"""
import hashlib
import html
import os
import re
import threading
import time

LOCAL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'guide')
VIDEO_META = {'ar': {'duration': 174}, 'en': {'duration': 174}, 'es': {'duration': 178}, 'ru': {'duration': 182}, 'zh': {'duration': 167}, 'fr': {'duration': 164}, 'tr': {'duration': 174}, 'pt': {'duration': 174}, 'de': {'duration': 186}, 'id': {'duration': 189}, 'hi': {'duration': 195}, 'fa': {'duration': 205}}
UPLOAD = {}   # uid → وقت انتهاء وضع رفع الفيديوهات

LANGS = [  # (code, flag, English label)
    ('ar', '🇸🇦', 'Arabic'), ('en', '🇬🇧', 'English'), ('es', '🇪🇸', 'Spanish'), ('ru', '🇷🇺', 'Russian'),
    ('zh', '🇨🇳', 'Chinese'), ('fr', '🇫🇷', 'French'), ('tr', '🇹🇷', 'Turkish'), ('pt', '🇧🇷', 'Portuguese'),
    ('de', '🇩🇪', 'German'), ('id', '🇮🇩', 'Indonesian'), ('hi', '🇮🇳', 'Hindi'), ('fa', '🇮🇷', 'Persian'),
]
CODES = [c for c, _f, _l in LANGS]
KEY_TEXT = 'guide_ann_text'          # النص العربي اللي عدّله الأدمن (HTML)
KEY_TR = 'guide_ann_tr'              # {lang: html} الترجمات المحفوظة
KEY_VIDEOS = 'guide_videos'          # {lang: {'file_id':..., 'kind': 'video'|'document'}}

DEFAULT_AR = (
    "🎬 <b>كيف تستخدم متجر LARA STOCK؟</b>\n\n"
    "فيديو قصير يشرح لك كل شي خطوة بخطوة:\n"
    "🛍 الشراء والاستلام الفوري\n"
    "💳 شحن الرصيد بكل الطرق\n"
    "👑 نظام VIP والإحالات\n"
    "🤖 ربط متجرك أو بوتك بالـ API\n\n"
    "👇 اختر لغتك وشاهد الشرح"
)


class GuideVideo:
    def __init__(self, ns):
        self.ns = ns
        self.bot = ns['bot']
        self.db = ns['db']
        self.log = ns.get('logger')
        self._lock = threading.Lock()

    # ───────── إعدادات ─────────
    def _get(self, key, default=None):
        try:
            row = self.db.settings.find_one({'key': key}, {'value': 1})
            return row.get('value', default) if row else default
        except Exception:
            return default

    def _set(self, key, value):
        self.db.settings.update_one({'key': key}, {'$set': {'value': value}}, upsert=True)

    def videos(self):
        v = self._get(KEY_VIDEOS, {}) or {}
        return v if isinstance(v, dict) else {}

    def ar_text(self):
        t = self._get(KEY_TEXT, None)
        return t if isinstance(t, str) and t.strip() else DEFAULT_AR

    # ───────── لغة الزبون ─────────
    def user_lang(self, uid):
        try:
            u = self.ns['get_user_data_full'](int(uid)) or {}
            code = u.get('ui_lang')
            if code in CODES:
                return code
        except Exception:
            pass
        try:
            return 'en' if self.ns['get_lang'](uid) == 'en' else 'ar'
        except Exception:
            return 'ar'

    # ───────── الفيديوهات الجاهزة مع البوت ─────────
    @staticmethod
    def local_file(code):
        path = os.path.join(LOCAL_DIR, f'guide_{code}.mp4')
        return path if os.path.isfile(path) else None

    @staticmethod
    def sig(path):
        st = os.stat(path)
        with open(path, 'rb') as fh:
            head = fh.read(65536)
        return f'{st.st_size}:{hashlib.sha1(head).hexdigest()[:16]}'

    def _store(self, code, msg, sig=None, manual=False):
        v = getattr(msg, 'video', None) or getattr(msg, 'document', None)
        if not v:
            return None
        with self._lock:
            vids = self.videos()
            vids[code] = {'file_id': v.file_id, 'kind': 'video' if getattr(msg, 'video', None) else 'document',
                          'sig': sig, 'manual': manual}
            self._set(KEY_VIDEOS, vids)
        return v.file_id

    def _upload(self, chat_id, code, path, caption=None, silent=False):
        meta = VIDEO_META.get(code, {})
        with open(path, 'rb') as fh:
            msg = self.bot.send_video(chat_id, fh, supports_streaming=True, width=720, height=1280,
                                      duration=meta.get('duration'), caption=caption, parse_mode='HTML',
                                      disable_notification=silent, timeout=180)
        self._store(code, msg, sig=self.sig(path))
        return msg

    def warm(self):
        """عند تشغيل البوت: يرفع الفيديوهات الجاهزة مرة وحدة للمالك ويحذفها، ويحفظ file_id
        → بعدها أي زبون يوصله الفيديو بثانية (تيليجرام يرسله من عنده، بدون رفع وبدون رامات)."""
        targets = [t for t in [self.ns.get('OWNER_ID')] if t]
        try:
            targets += [int(u['user_id']) for u in self.db.users.find({'is_admin': 1}, {'user_id': 1}).limit(10)
                        if u.get('user_id') and int(u['user_id']) not in targets]
        except Exception:
            pass
        if not targets:
            return
        for code in CODES:
            path = self.local_file(code)
            if not path:
                continue
            row = self.videos().get(code) or {}
            if row.get('manual') or (row.get('file_id') and row.get('sig') == self.sig(path)):
                continue
            for owner in list(targets):           # أول أدمن يستقبل (المالك ممكن حسابه موقوف)
                try:
                    msg = self._upload(owner, code, path, silent=True)
                    try:
                        self.bot.delete_message(owner, msg.message_id)
                    except Exception:
                        pass
                    break
                except Exception as e:
                    if getattr(e, 'error_code', None) in (400, 403):
                        targets.remove(owner)       # ما يقدر يستقبل ⇒ نجرب اللي بعده
                        continue
                    if self.log:
                        self.log.exception('guide video warm %s failed', code)
                    break
            time.sleep(3)

    # ───────── إرسال الفيديو ─────────
    def send_video(self, chat_id, lang):
        vids = self.videos()
        order = [lang] + [c for c in ('en', 'ar') if c != lang]
        cap_for = lambda c: ("🎬 <b>شرح استخدام متجر LARA STOCK</b>" if c == 'ar'
                             else "🎬 <b>How to use LARA STOCK</b>")
        for code in order:
            row = vids.get(code) or {}
            if row.get('file_id'):
                kw = dict(caption=cap_for(code), parse_mode='HTML')
                try:
                    if row.get('kind') == 'document':
                        self.bot.send_document(chat_id, row['file_id'], **kw)
                    else:
                        self.bot.send_video(chat_id, row['file_id'], supports_streaming=True, **kw)
                    return True
                except Exception:
                    if self.log:
                        self.log.warning('guide file_id for %s failed, re-uploading', code)
            path = self.local_file(code)
            if path:
                try:
                    self._upload(chat_id, code, path, caption=cap_for(code))
                    return True
                except Exception:
                    if self.log:
                        self.log.exception('guide upload %s failed', code)
        msg = ("🎬 فيديو الشرح بيكون جاهز قريب، تابعنا 💙" if lang == 'ar'
               else "🎬 The guide video is coming soon, stay tuned 💙")
        self.bot.send_message(chat_id, msg)
        return False

    # ───────── المنشور ─────────
    def markup(self):
        ns = self.ns
        bot_u = ns['get_bot_username']()
        mk = ns['InlineKeyboardMarkup'](row_width=2)
        btns = [ns['InlineKeyboardButton'](f'{flag} {label}', url=f'https://t.me/{bot_u}?start=guide_{code}')
                for code, flag, label in LANGS]
        mk.add(*btns)
        return mk

    def translate_all(self, ar_html):
        """يترجم النص (مع الحفاظ على التنسيق والإيموجي والروابط) لكل اللغات ويحفظ النتيجة."""
        ns = self.ns
        split, resolve, join = ns['_bx_split'], ns['_bx_resolve'], ns['_bx_join']
        out = {'ar': ar_html}
        for code in CODES[1:]:
            try:
                parts, need = [], set()
                split(ar_html, code, True, parts, need)
                res = resolve(code, need, live=True)
                if need and len(res) < len(need):        # محاولة ثانية للي ما ترجم
                    res.update(resolve(code, need - set(res), live=True))
                out[code] = join(parts, res)
            except Exception:
                if self.log:
                    self.log.exception('guide translate %s failed', code)
                out[code] = ar_html
        self._set(KEY_TR, out)
        return out

    def texts(self):
        tr = self._get(KEY_TR, None)
        if not isinstance(tr, dict) or tr.get('ar') != self.ar_text():
            return None
        return tr

    # ───────── لوحة الأدمن ─────────
    def admin_menu(self, uid):
        ns = self.ns
        vids = self.videos()
        have = [f'{f}' for c, f, _l in LANGS if c in vids]
        miss = [f'{f}' for c, f, _l in LANGS if c not in vids]
        tr = self.texts()
        mk = ns['InlineKeyboardMarkup'](row_width=1)
        mk.add(ns['InlineKeyboardButton']('✏️ تعديل النص العربي', callback_data='gv_edit'))
        mk.add(ns['CustomInlineButton']('📤 أعطني المنشور بكل اللغات', callback_data='gv_posts', style='success'))
        mk.add(ns['InlineKeyboardButton']('🎬 رفع فيديوهات الشرح', callback_data='gv_upload'))
        mk.add(ns['InlineKeyboardButton']('👀 جرّب زر الشرح (لغتي)', callback_data='open_guide'))
        if isinstance(self._get(KEY_TEXT, None), str):
            mk.add(ns['InlineKeyboardButton']('↩️ رجوع للنص الافتراضي', callback_data='gv_reset'))
        mk.add(ns['InlineKeyboardButton']('🔙 لوحة الإدارة', callback_data='admin_panel_main'))
        self.bot.send_message(uid,
            "🎬 <b>منشور شرح الموقع</b>\n\n"
            f"الفيديوهات المرفوعة ({len(have)}/{len(LANGS)}): {' '.join(have) or '—'}\n"
            f"الناقصة: {' '.join(miss) or 'لا شي ✅'}\n"
            f"الترجمات: {'جاهزة ✅' if tr else 'تنجهز عند أول طلب للمنشور'}\n\n"
            "• عدّل النص العربي ← ينحفظ ويترجم لكل اللغات تلقائياً.\n"
            "• «أعطني المنشور» يرسل لك رسالة لكل لغة تحتها أزرار اللغات — حوّلها للقناة (Forward) والأزرار تنتقل معها.\n"
            "• أي زر بالقناة يفتح البوت ويرسل الفيديو بنفس اللغة.",
            parse_mode='HTML', reply_markup=mk)
        try:
            self.bot.send_message(uid, self.ar_text(), parse_mode='HTML', reply_markup=self.markup(),
                                  disable_web_page_preview=True)
        except Exception:
            pass

    def send_posts(self, uid):
        tr = self.texts()
        if not tr:
            self.bot.send_message(uid, '⏳ أترجم المنشور لكل اللغات… ثواني.')
            tr = self.translate_all(self.ar_text())
        mk = self.markup()
        for code, flag, label in LANGS:
            text = tr.get(code) or self.ar_text()
            try:
                self.bot.send_message(uid, text, parse_mode='HTML', reply_markup=mk,
                                      disable_web_page_preview=True)
            except Exception as e:
                self.bot.send_message(uid, f'❌ {flag} {label}: {html.escape(str(e)[:150])}', parse_mode='HTML')
        self.bot.send_message(uid,
            "☝️ <b>هذي المنشورات جاهزة بكل اللغات.</b>\n"
            "اضغط مطوّلاً على اللي تبيه ← <b>Forward</b> ← قناتك. الأزرار تنتقل معه.",
            parse_mode='HTML')

    # ───────── رفع الفيديوهات ─────────
    def detect_lang(self, message):
        names = []
        for att in ('video', 'document', 'animation'):
            obj = getattr(message, att, None)
            if obj is not None and getattr(obj, 'file_name', None):
                names.append(obj.file_name)
        if message.caption:
            names.append(message.caption)
        for s in names:
            s = str(s).lower()
            m = re.search(r'(?:guide|lara|explainer)[_\-\s]*([a-z]{2})\b', s) or re.search(r'\b([a-z]{2})\b', s)
            if m and m.group(1) in CODES:
                return m.group(1)
            if '_en' in s or s.endswith('en.mp4'):
                return 'en'
        return None

    def save_upload(self, message):
        """يرجّع كود اللغة اللي انحفظ أو None."""
        obj, kind = getattr(message, 'video', None), 'video'
        if obj is None:
            doc = getattr(message, 'document', None)
            if doc is not None and str(getattr(doc, 'mime_type', '') or '').startswith('video'):
                obj, kind = doc, 'document'
        if obj is None:
            return None
        code = self.detect_lang(message)
        if not code:
            return False
        with self._lock:
            vids = self.videos()
            vids[code] = {'file_id': obj.file_id, 'kind': kind, 'manual': True}
            self._set(KEY_VIDEOS, vids)
        return code


def install(ns):
    gv = GuideVideo(ns)
    bot, types = ns['bot'], ns['types']
    admin_required, safe_next_step = ns['admin_required'], ns['safe_next_step']
    is_admin = ns['_is_admin_check']

    def _ack(call, text=None):
        try:
            bot.answer_callback_query(call.id, text)
        except Exception:
            pass

    @bot.callback_query_handler(func=lambda c: c.data == 'open_guide')
    def _open_guide(call):
        _ack(call)
        gv.send_video(call.message.chat.id, gv.user_lang(call.from_user.id))

    # /start guide_xx — قبل معالج /start العادي
    def _start_guide(message):
        parts = (message.text or '').split(maxsplit=1)
        code = parts[1][len('guide_'):] if len(parts) > 1 else ''
        gv.send_video(message.chat.id, code if code in CODES else gv.user_lang(message.from_user.id))

    try:
        h = bot._build_handler_dict(_start_guide, commands=['start'],
                                    func=lambda m: bool(re.match(r'^/start(@\w+)?\s+guide_[a-z]{2}\s*$', m.text or '')))
        bot.message_handlers.insert(0, h)
    except Exception:
        if ns.get('logger'):
            ns['logger'].exception('guide deep-link handler not installed')

    @bot.callback_query_handler(func=lambda c: c.data == 'gv_menu')
    @admin_required
    def _menu(call):
        _ack(call)
        gv.admin_menu(call.from_user.id)

    @bot.callback_query_handler(func=lambda c: c.data == 'gv_posts')
    @admin_required
    def _posts(call):
        _ack(call)
        gv.send_posts(call.from_user.id)

    @bot.callback_query_handler(func=lambda c: c.data == 'gv_reset')
    @admin_required
    def _reset(call):
        _ack(call, '↩️ رجع النص الافتراضي')
        gv.db.settings.delete_one({'key': KEY_TEXT})
        gv.admin_menu(call.from_user.id)

    @bot.callback_query_handler(func=lambda c: c.data == 'gv_edit')
    @admin_required
    def _edit(call):
        _ack(call)
        uid = call.from_user.id
        bot.clear_step_handler_by_chat_id(chat_id=uid)
        msg = bot.send_message(uid,
            "✏️ <b>أرسل النص العربي للمنشور</b>\n\n"
            "اكتبه بالتنسيق اللي تبيه (عريض، مائل، روابط، إيموجي Premium) — ينحفظ مثل ما هو، "
            "وبعدها أترجمه لكل اللغات تلقائياً.\n\n"
            "النص الحالي تحت ⬇️ انسخه وعدّل عليه. للإلغاء أرسل: <code>الغاء</code>", parse_mode='HTML')
        try:
            bot.send_message(uid, gv.ar_text(), parse_mode='HTML', disable_web_page_preview=True)
        except Exception:
            pass
        bot.register_next_step_handler(msg, _edit_save)

    @safe_next_step
    def _edit_save(message):
        uid = message.from_user.id
        if not is_admin(uid):
            return
        text = message.text or ''
        if not text.strip() or text.strip().startswith('/'):
            return
        if text.strip().lower() in ('الغاء', 'إلغاء', 'cancel'):
            bot.send_message(uid, '❌ تم الإلغاء.')
            return
        if len(text) > 3500:
            msg = bot.send_message(uid, f'❌ النص طويل ({len(text)} حرف). الحد 3500. أرسله أقصر:')
            bot.register_next_step_handler(msg, _edit_save)
            return
        try:
            new_html = message.html_text
        except Exception:
            new_html = html.escape(text)
        gv._set(KEY_TEXT, new_html)
        bot.send_message(uid, '✅ انحفظ. ⏳ أترجمه لكل اللغات…')
        gv.translate_all(new_html)
        gv.send_posts(uid)

    @bot.callback_query_handler(func=lambda c: c.data == 'gv_upload')
    @admin_required
    def _upload(call):
        _ack(call)
        uid = call.from_user.id
        bot.clear_step_handler_by_chat_id(chat_id=uid)
        UPLOAD[uid] = time.time() + 1800
        bot.send_message(uid,
            "🎬 <b>أرسل فيديوهات الشرح</b>\n\n"
            "تقدر ترسلها كلها مرة وحدة (كفيديو أو كملف).\n"
            "أعرف لغة كل فيديو من اسم الملف <code>guide_ar.mp4</code>، <code>guide_en.mp4</code>…\n"
            "أو اكتب كود اللغة بالتعليق: " + ' '.join(f'<code>{c}</code>' for c in CODES) + "\n\n"
            "لما تخلص أرسل: <code>تم</code>", parse_mode='HTML')

    def _uploading(m):
        try:
            return UPLOAD.get(m.from_user.id, 0) > time.time()
        except Exception:
            return False

    @bot.message_handler(content_types=['video', 'document'], func=_uploading)
    def _upload_media(message):
        uid = message.from_user.id
        if not is_admin(uid):
            return
        code = gv.save_upload(message)
        if code:
            flag = dict((c, f) for c, f, _l in LANGS)[code]
            bot.reply_to(message, f'✅ {flag} انحفظ فيديو <b>{code}</b>', parse_mode='HTML')
        elif code is False:
            bot.reply_to(message, '❓ ما عرفت لغة هالفيديو. أرسله مرة ثانية واكتب كود اللغة بالتعليق (مثل <code>ar</code>).',
                         parse_mode='HTML')

    @bot.message_handler(content_types=['text'], func=lambda m: _uploading(m) and (m.text or '').strip().lower() in ('تم', 'done', 'الغاء', 'إلغاء', 'cancel'))
    def _upload_done(message):
        UPLOAD.pop(message.from_user.id, None)
        gv.admin_menu(message.from_user.id)

    for _h in (_upload_media, _upload_done):   # قبل أي معالج نصوص/ملفات عام
        try:
            hd = next(x for x in bot.message_handlers if x['function'] is _h)
            bot.message_handlers.remove(hd)
            bot.message_handlers.insert(0, hd)
        except Exception:
            pass

    threading.Thread(target=lambda: (time.sleep(25), gv.warm()), daemon=True, name='guide-video-warm').start()
    return gv
