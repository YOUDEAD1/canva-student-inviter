from __future__ import annotations

import asyncio
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from .ai_client import AIClient, AIClientError
from .storage import ChatMessage, SupportStorage
from .store_adapter import StoreAdapter

HOST = "127.0.0.1"
PORT = 8765

HTML_PAGE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>اختبار الدعم الفني بالذكاء الاصطناعي</title>
  <style>
    :root {
      --bg: #0f172a;
      --panel: #1e293b;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --user: #0284c7;
      --bot: #334155;
      --warn: #f59e0b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      display: flex;
      flex-direction: column;
      height: 100vh;
    }
    header {
      padding: 14px 20px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }
    header h1 { margin: 0; font-size: 16px; }
    .header-actions { display: flex; gap: 8px; }
    #chat {
      flex: 1;
      overflow-y: auto;
      padding: 20px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .msg {
      max-width: 78%;
      padding: 10px 14px;
      border-radius: 12px;
      line-height: 1.6;
      white-space: pre-wrap;
      font-size: 14px;
    }
    .msg.user { align-self: flex-start; background: var(--user); }
    .msg.assistant { align-self: flex-end; background: var(--bot); border: 1px solid var(--border); }
    .msg.meta { align-self: center; background: transparent; color: var(--warn); font-size: 12px; }
    footer {
      padding: 12px 20px;
      background: var(--panel);
      border-top: 1px solid var(--border);
      display: flex;
      gap: 10px;
    }
    footer textarea {
      flex: 1;
      resize: none;
      height: 46px;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-family: inherit;
      font-size: 14px;
    }
    button {
      padding: 9px 16px;
      border: none;
      border-radius: 10px;
      background: var(--accent);
      color: #082f49;
      font-weight: 700;
      cursor: pointer;
    }
    button.secondary {
      background: transparent;
      color: var(--muted);
      border: 1px solid var(--border);
    }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.72);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 460px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .modal h2 { margin: 0; font-size: 16px; }
    .modal p { margin: 0; font-size: 13px; color: var(--muted); }
    .modal input {
      width: 100%;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
    }
    .key-list {
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px;
      font-size: 13px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .modal-actions { display: flex; justify-content: flex-end; gap: 8px; }
  </style>
</head>
<body>
  <header>
    <h1>اختبار الدعم الفني المحلي</h1>
    <div class="header-actions">
      <button class="secondary" onclick="openAdminModal()">إعدادات الأدمن</button>
      <button class="secondary" onclick="clearChat()">مسح المحادثة</button>
    </div>
  </header>

  <div id="chat">
    <div class="msg meta">أهلاً بك! اكتب رسالة العميل التجريبية بالأسفل لاختبار رد الدعم الفني.</div>
  </div>

  <footer>
    <textarea id="input" placeholder="اكتب رسالة العميل هنا... (Enter للإرسال)"></textarea>
    <button id="sendBtn" onclick="sendMessage()">إرسال</button>
  </footer>

  <div id="adminModal" class="modal-backdrop">
    <div class="modal">
      <h2>إعدادات الأدمن</h2>
      <p>يمكنك إضافة مفاتيح AI أو ربط سيشن حساب الدعم (Telegram Session) مع بقاء نفس ذاكرة المحادثات كما هي.</p>
      <div id="keyList" class="key-list">جاري التحميل...</div>
      <input id="newKeyInput" type="password" placeholder="أدخل مفتاح AI جديد..." />
      <button onclick="addAdminKey()">إضافة مفتاح AI</button>
      <hr style="border:0;border-top:1px solid var(--border);width:100%;margin:4px 0;" />
      <p id="sessionState">حالة سيشن الدعم: جاري التحميل...</p>
      <input id="sessionInput" type="password" placeholder="أدخل Telegram StringSession لحساب الدعم..." />
      <p id="adminStatus"></p>
      <div class="modal-actions">
        <button class="secondary" onclick="closeAdminModal()">إغلاق</button>
        <button onclick="saveSupportSession()">حفظ سيشن الدعم</button>
      </div>
    </div>
  </div>

  <script>
    const chatEl = document.getElementById("chat");
    const inputEl = document.getElementById("input");
    const sendBtn = document.getElementById("sendBtn");
    let history = [];

    function appendMsg(role, text) {
      const div = document.createElement("div");
      div.className = "msg " + role;
      div.textContent = text;
      chatEl.appendChild(div);
      chatEl.scrollTop = chatEl.scrollHeight;
    }

    function clearChat() {
      history = [];
      chatEl.innerHTML = '<div class="msg meta">تم مسح المحادثة.</div>';
    }

    async function openAdminModal() {
      document.getElementById("adminModal").classList.add("open");
      document.getElementById("adminStatus").textContent = "";
      await refreshKeys();
    }

    function closeAdminModal() {
      document.getElementById("adminModal").classList.remove("open");
    }

    async function refreshKeys() {
      const listEl = document.getElementById("keyList");
      try {
        const res = await fetch("/api/admin/keys");
        const data = await res.json();
        if (!data.keys || data.keys.length === 0) {
          listEl.textContent = "لا توجد مفاتيح مسجلة.";
        } else {
          listEl.innerHTML = data.keys.map((k, i) => `<div>${i + 1}. ${k}</div>`).join("");
        }
        const sRes = await fetch("/api/admin/session");
        const sData = await sRes.json();
        document.getElementById("sessionState").textContent = sData.configured
          ? "حالة سيشن الدعم: محفوظ ✅"
          : "حالة سيشن الدعم: غير مربوط ❌";
      } catch (e) {
        listEl.textContent = "تعذر جلب المفاتيح.";
      }
    }

    async function saveSupportSession() {
      const sInput = document.getElementById("sessionInput");
      const statusEl = document.getElementById("adminStatus");
      const session = sInput.value.trim();
      if (!session) {
        statusEl.textContent = "أدخل السيشن أولاً.";
        return;
      }
      const res = await fetch("/api/admin/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session: session })
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = "خطأ: " + (data.error || res.statusText);
        return;
      }
      sInput.value = "";
      statusEl.textContent = "تم حفظ سيشن حساب الدعم بنجاح ✅";
      await refreshKeys();
    }

    async function addAdminKey() {
      const keyInput = document.getElementById("newKeyInput");
      const statusEl = document.getElementById("adminStatus");
      const key = keyInput.value.trim();
      if (!key) {
        statusEl.textContent = "أدخل المفتاح أولاً.";
        return;
      }
      const res = await fetch("/api/admin/keys", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: key })
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = "خطأ: " + (data.error || res.statusText);
        return;
      }
      keyInput.value = "";
      statusEl.textContent = "تمت إضافة المفتاح بنجاح مع الحفاظ على نفس الذاكرة.";
      await refreshKeys();
    }

    inputEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });

    async function sendMessage() {
      const text = inputEl.value.trim();
      if (!text) return;

      inputEl.value = "";
      appendMsg("user", text);
      history.push({ role: "user", content: text });
      sendBtn.disabled = true;

      try {
        const res = await fetch("/api/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ history: history })
        });
        const data = await res.json();
        if (!res.ok) {
          appendMsg("meta", "خطأ: " + (data.error || res.statusText));
          history.pop();
        } else {
          appendMsg("assistant", data.reply);
          history.push({ role: "assistant", content: data.reply });
          if (data.escalated) {
            appendMsg("meta", "⚠️ تم تفعيل التحويل للدعم البشري [ESCALATE]");
          }
        }
      } catch (err) {
        appendMsg("meta", "تعذر الاتصال بالسيرفر المحلي: " + err.message);
        history.pop();
      } finally {
        sendBtn.disabled = false;
        inputEl.focus();
      }
    }
  </script>
</body>
</html>
"""


def _get_storage() -> SupportStorage:
    load_dotenv(override=True)
    db_path = Path(os.getenv("DB_PATH", "data/support.db").strip())
    enc_key = os.getenv("SESSION_ENCRYPTION_KEY", "").strip()
    return SupportStorage(db_path, enc_key)


def _collect_all_keys(storage: SupportStorage) -> list[str]:
    load_dotenv(override=True)
    keys: list[str] = []
    for source in (os.getenv("AI_API_KEYS", ""), os.getenv("AI_API_KEY", "")):
        for part in source.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in keys:
                keys.append(cleaned)
    for saved in storage.get_ai_api_keys():
        if saved not in keys:
            keys.append(saved)
    return keys


def _mask_key(k: str) -> str:
    if len(k) <= 10:
        return "*" * len(k)
    return f"{k[:6]}...{k[-4:]}"


async def _handle_chat_async(payload: dict[str, Any]) -> dict[str, Any]:
    storage = _get_storage()
    try:
        api_keys = _collect_all_keys(storage)
    finally:
        storage.close()

    if not api_keys:
        raise ValueError("لا يوجد AI API Key مسجل. أضف مفتاحاً من إعدادات الأدمن.")

    provider = os.getenv("AI_PROVIDER", "gemini").strip()
    base_url = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").strip()
    model = os.getenv("AI_MODEL", "gemini-3.5-flash-lite").strip()

    raw_history = payload.get("history") or []
    history = [
        ChatMessage(
            role=str(item.get("role", "user")),
            content=str(item.get("content", "")),
            created_at="",
        )
        for item in raw_history
        if isinstance(item, dict) and str(item.get("content", "")).strip()
    ]
    if not history:
        raise ValueError("الرسالة فارغة")

    store_adapter = StoreAdapter(
        mode=os.getenv("STORE_DB_MODE", "unconfigured"),
        api_url=os.getenv("STORE_API_URL", ""),
        api_key=os.getenv("STORE_API_KEY", ""),
        mongo_uri=os.getenv("MONGO_URI", ""),
        mongo_db_name=os.getenv("MONGO_DB_NAME", "shop_db"),
    )
    ai = AIClient(
        provider=provider,
        api_keys=api_keys,
        base_url=base_url,
        model=model,
        knowledge_file=Path(os.getenv("KNOWLEDGE_FILE", "data/store_knowledge.md")),
        store_docs_dir=Path(os.getenv("STORE_DOCS_DIR", "data/store_docs")),
        store_adapter=store_adapter,
        language=os.getenv("BOT_LANGUAGE", "ar"),
    )
    try:
        reply = await ai.generate_reply("عميل تجريبي", history)
        return {"reply": reply.text, "escalated": reply.escalated}
    finally:
        await ai.close()
        await store_adapter.close()


class WebTesterHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path in {"/", "/index.html"}:
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/api/admin/keys":
            storage = _get_storage()
            try:
                keys = _collect_all_keys(storage)
                self._send_json(HTTPStatus.OK, {"keys": [_mask_key(k) for k in keys]})
            finally:
                storage.close()
            return

        if self.path == "/api/admin/session":
            storage = _get_storage()
            try:
                saved = storage.get_support_session() or os.getenv("TG_SUPPORT_SESSION", "").strip()
                self._send_json(HTTPStatus.OK, {"configured": bool(saved)})
            finally:
                storage.close()
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/admin/session":
            session_str = str(payload.get("session", "")).strip()
            if not session_str:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "السيشن فارغ"})
                return
            storage = _get_storage()
            try:
                storage.save_support_session(session_str)
                self._send_json(HTTPStatus.OK, {"configured": True})
            finally:
                storage.close()
            return

        if self.path == "/api/admin/keys":
            new_key = str(payload.get("key", "")).strip()
            if not new_key:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "المفتاح فارغ"})
                return
            storage = _get_storage()
            try:
                existing = _collect_all_keys(storage)
                if new_key in existing:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "المفتاح موجود مسبقاً"})
                    return
                saved = storage.get_ai_api_keys()
                saved.append(new_key)
                storage.save_ai_api_keys(saved)
                self._send_json(HTTPStatus.OK, {"count": len(existing) + 1})
            finally:
                storage.close()
            return

        if self.path == "/api/chat":
            try:
                result = asyncio.run(_handle_chat_async(payload))
                self._send_json(HTTPStatus.OK, result)
            except (ValueError, AIClientError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _send_json(self, status: HTTPStatus, data: dict[str, Any]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), WebTesterHandler)
    print(f"Local AI Support Tester running at http://{HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
