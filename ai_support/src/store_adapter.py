from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from bson import ObjectId
from pymongo import MongoClient, ReturnDocument

_EVM_PUBLIC_RPCS: dict[str, tuple[str, dict[str, tuple[str, int]]]] = {
    "bsc": (
        "https://bsc-dataseed.binance.org/",
        {
            "0x55d398326f99059ff775485246999027b3197955": ("USDT", 18),
            "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": ("USDC", 18),
        },
    ),
    "opbnb": (
        "https://opbnb-mainnet-rpc.bnbchain.org",
        {"0x9e5aac1ba1a2e6aed6b32689dfcf62a509ca96f3": ("USDT", 18)},
    ),
    "polygon": (
        "https://polygon-rpc.com",
        {
            "0xc2132d05d31c914a87c6611c10748aeb04b58e8f": ("USDT", 6),
            "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359": ("USDC", 6),
        },
    ),
    "arbitrum": (
        "https://arb1.arbitrum.io/rpc",
        {
            "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9": ("USDT", 6),
            "0xaf88d065e77c8cc2239327c5edb3a432268e5831": ("USDC", 6),
        },
    ),
    "base": (
        "https://mainnet.base.org",
        {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6)},
    ),
    "ethereum": (
        "https://ethereum-rpc.publicnode.com",
        {
            "0xdac17f958d2ee523a2206206994597c13d831ec7": ("USDT", 6),
            "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": ("USDC", 6),
        },
    ),
}
_TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
_STORE_DEFAULT_SUPPLIERS: dict[str, str] = {
    "prodseller": "ProdsellerSupport",
    "insightxpro": "insightXpro_bot",
}

_PRODUCT_FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("chatgpt", ("chatgpt", "gpt", "شات جي بي تي", "شات جبت")),
    ("manus", ("manus", "مانوس")),
    ("replit", ("replit", "ربلت", "ريبلت")),
    ("joinsecret", ("joinsecret", "join secret", "جوين سيكريت")),
    ("capcut", ("capcut", "كاب كات", "كابكت")),
    ("bolt", ("bolt.new", "bolt", "بولت")),
    ("lovable", ("lovable", "لوفابل")),
    ("granola", ("granola", "جرانولا")),
    ("gemini", ("gemini", "google ai", "جيميني", "جمني")),
    ("claude", ("claude", "كلود")),
    ("canva", ("canva", "كانفا")),
    ("elevenlabs", ("elevenlabs", "eleven labs", "اليفن")),
    ("osn", ("osn",)),
    ("netflix", ("netflix", "نتفلكس", "نتفليكس")),
    ("prime", ("prime video", "amazon prime", "برايم")),
    ("grok", ("grok", "supergrok", "جروك")),
    ("adobe", ("adobe", "ادوبي")),
    ("figma", ("figma", "فيجما")),
    ("notion", ("notion", "نوشن")),
    ("coursera", ("coursera", "كورسيرا")),
    ("youtube", ("youtube", "يوتيوب")),
    ("spotify", ("spotify", "سبوتيفاي")),
    ("discord", ("discord", "nitro", "ديسكورد")),
    ("xbox", ("xbox", "game pass")),
    ("higgsfield", ("higgsfield",)),
    ("kling", ("kling",)),
    ("muse", ("muse",)),
    ("hotmail", ("hotmail", "outlook", "هوتميل")),
    ("gmail", ("gmail",)),
    ("codex", ("codex",)),
)

_NEGATED_RULE_RX = re.compile(
    r"(?:لا\s+علاقة|ليس\s+(?:مزود|مورد|مسؤول)|غير\s+مسؤول|ممنوع\s+(?:تعويض|تحويل)|باستثناء|عدا\b|not\s+for\b|except\b)",
    re.IGNORECASE,
)


def _extract_product_families(text: str) -> list[str]:
    low = (text or "").lower()
    if not low.strip():
        return []
    found: list[str] = []
    for fam, kws in _PRODUCT_FAMILIES:
        for kw in kws:
            if kw in low:
                if fam not in found:
                    found.append(fam)
                break
    return found


def _split_pos_neg_families(text: str) -> tuple[list[str], list[str]]:
    pos: list[str] = []
    neg: list[str] = []
    for clause in re.split(r"[.\n؛!]+", str(text or "")):
        c = clause.strip()
        if not c:
            continue
        fams = _extract_product_families(c)
        if not fams:
            continue
        if _NEGATED_RULE_RX.search(c):
            for f in fams:
                if f not in neg:
                    neg.append(f)
        else:
            for f in fams:
                if f not in pos:
                    pos.append(f)
    return pos, neg


def _normalize_tx_id(tx_id: str) -> str:
    """Match Lara-store/bot.py normalize_tx_id exactly."""
    if not tx_id:
        return ""
    s = re.sub(r"\s+", "", str(tx_id).strip())
    s = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]", "", s).lower()
    if s.startswith("0x"):
        s = s[2:]
    if not any(c in s for c in "=/+"):
        s = re.sub(r"[^a-z0-9]", "", s)
    return s


def _uid_query(uid: Any) -> dict[str, Any]:
    try:
        ival = int(uid)
        return {"$in": [ival, str(ival)]}
    except Exception:
        return {"$in": [uid, str(uid)]}


def _get_store_wallets(db: Any) -> dict[str, set[str]]:
    wallets: dict[str, set[str]] = {"evm": set(), "trc20": set(), "ton": set(), "ltc": set(), "sol": set()}
    try:
        keys = {
            "usdt_bep20_address": "evm",
            "bybit_addr_bep20": "evm",
            "evm_address": "evm",
            "polygon_address": "evm",
            "arbitrum_address": "evm",
            "base_address": "evm",
            "usdt_address": "trc20",
            "bybit_addr_trc20": "trc20",
            "ton_address": "ton",
            "ltc_address": "ltc",
            "usdt_sol_address": "sol",
            "usdc_sol_address": "sol",
        }
        for s in db["settings"].find({"key": {"$in": list(keys.keys())}}, {"key": 1, "value": 1}):
            val = str(s.get("value") or "").strip()
            if not val or val == "Not Set":
                continue
            fam = keys.get(str(s.get("key") or ""))
            if fam == "evm":
                wallets["evm"].add(val.lower())
            elif fam:
                wallets[fam].add(val)
    except Exception:
        pass
    return wallets


@dataclass(frozen=True)
class OrderRecord:
    order_id: str
    customer_id: str
    product_name: str
    purchased_at: str
    has_warranty: Optional[bool]
    warranty_minutes: Optional[int]
    warranty_expires_at: str
    warranty_expired_at_complaint: Optional[bool]
    warranty_details: str
    status: str
    delivered_email: str = ""
    delivered_credentials: str = ""
    verified: bool = True
    format_hint: str = ""
    product_description: str = ""


@dataclass(frozen=True)
class StoreLookupResult:
    configured: bool
    found: bool
    orders: list[OrderRecord]
    error: str = ""

    def to_prompt_dict(self) -> dict[str, Any]:
        if not self.configured:
            return {
                "configured": False,
                "found": False,
                "message": (
                    "قاعدة بيانات المتجر الخارجية غير مربوطة بعد في الإعدادات. "
                    "لا تخترع أي بيانات طلب أو ضمان؛ اطلب من العميل رقم الطلب وحوّل الحالة للدعم البشري إذا لزم."
                ),
            }
        if self.error:
            return {"configured": True, "found": False, "error": self.error}
        if not self.found:
            return {
                "configured": True,
                "found": False,
                "message": "لم يتم العثور على طلبات مطابقة لهذا المعرف.",
            }
        return {
            "configured": True,
            "found": True,
            "orders": [
                {
                    "order_id": o.order_id,
                    "customer_id": o.customer_id,
                    "product_name": o.product_name,
                    "purchased_at": o.purchased_at,
                    "has_warranty": o.has_warranty,
                    "warranty_minutes": o.warranty_minutes,
                    "warranty_expires_at": o.warranty_expires_at,
                    "warranty_expired_at_complaint": o.warranty_expired_at_complaint,
                    "warranty_details": o.warranty_details,
                    "status": o.status,
                    "delivered_email": o.delivered_email,
                    "delivered_credentials": o.delivered_credentials,
                    "verified": o.verified,
                    "format_hint": o.format_hint,
                    "product_description": o.product_description,
                }
                for o in self.orders
            ],
        }


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.title = ""
        self._in_title = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"}:
            self._skip = True
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript"}:
            self._skip = False
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_title and not self.title:
            self.title = cleaned[:160]
        else:
            self.parts.append(cleaned)


def parse_warranty_info(desc: str, product_name: str = "") -> tuple[Optional[bool], Optional[int], str]:
    """Infer (has_warranty, duration_minutes, details) from product description and name."""
    combined = f"{product_name}\n{desc}".strip()
    if not combined:
        return None, None, "غير محدد في وصف المنتج"

    lowered = combined.lower()
    if "بدون ضمان" in combined or "no warranty" in lowered or "without warranty" in lowered or "-nw" in lowered:
        # Check if there is a short login support window like "10 دقائق"
        m_min = re.search(r"(\d+)\s*(?:دقيقة|دقائق|min|mins|minute|minutes)", lowered)
        mins = int(m_min.group(1)) if m_min else 0
        return False, mins, desc.strip()[:350] or product_name

    if "حتى تسجيل الدخول" in combined or "until login" in lowered or "login warranty" in lowered:
        return True, 30, desc.strip()[:350] or product_name

    # Look for explicit warranty duration
    patterns = [
        (r"(\d+)\s*(?:دقيقة|دقائق|min|mins|minute|minutes)", 1),
        (r"(\d+)\s*(?:ساعة|ساعات|hr|hrs|hour|hours|h\b)", 60),
        (r"(\d+)\s*(?:يوم|أيام|ايام|day|days|d\b|dw\b)", 60 * 24),
        (r"(\d+)\s*(?:شهر|شهور|أشهر|month|months|m\b)", 60 * 24 * 30),
        (r"(\d+)\s*(?:سنة|سنوات|عام|year|years|y\b)", 60 * 24 * 365),
    ]
    has_kw = ("ضمان" in combined) or ("warranty" in lowered) or ("guarantee" in lowered) or ("dw" in lowered) or ("-fw" in lowered)
    for pat, mult in patterns:
        m = re.search(pat, lowered)
        if m and has_kw:
            return True, int(m.group(1)) * mult, desc.strip()[:350] or product_name

    if has_kw:
        return True, None, desc.strip()[:350] or product_name
    return None, None, desc.strip()[:350] or product_name


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _format_ts(value: Any, fallback_oid: Any = None) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(fallback_oid, ObjectId):
        return fallback_oid.generation_time.isoformat()
    return "غير متوفر"


def _is_safe_public_url(url: str) -> tuple[bool, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "رابط غير صالح (يُسمح فقط بـ http/https)"
    host = (parsed.hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return False, "ممنوع فحص عناوين داخلية"
    try:
        ip = socket.gethostbyname(host)
        ip_obj = ipaddress.ip_address(ip)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            return False, "عنوان الشبكة خاص أو غير مسموح"
    except Exception:
        return False, "تعذر حل اسم النطاق (DNS)"
    return True, host


class StoreAdapter:
    """Adapter for querying external store orders, products, TXIDs, and safely inspecting URLs."""

    def __init__(
        self,
        mode: str = "unconfigured",
        api_url: str = "",
        api_key: str = "",
        mongo_uri: str = "",
        mongo_db_name: str = "shop_db",
        timeout_seconds: float = 15.0,
    ) -> None:
        self._mode = mode.strip().lower() or "unconfigured"
        self._api_url = api_url.strip().rstrip("/")
        self._api_key = api_key.strip()
        self._mongo_uri = mongo_uri.strip()
        self._mongo_db_name = mongo_db_name.strip() or "shop_db"
        self._http = httpx.AsyncClient(timeout=timeout_seconds)
        self._mongo_client: Optional[MongoClient] = None

    @property
    def is_configured(self) -> bool:
        return self._mode != "unconfigured"

    def _get_mongo_db(self):
        if not self._mongo_uri:
            raise ValueError("MONGO_URI is not set")
        if self._mongo_client is None:
            self._mongo_client = MongoClient(
                self._mongo_uri, serverSelectionTimeoutMS=8000
            )
        return self._mongo_client[self._mongo_db_name]

    async def close(self) -> None:
        await self._http.aclose()
        if self._mongo_client is not None:
            self._mongo_client.close()
            self._mongo_client = None

    async def lookup_orders(
        self,
        query: str,
        complaint_time_iso: str = "",
        requesting_user_id: Optional[int] = None,
        verification_email: str = "",
    ) -> StoreLookupResult:
        cleaned = query.strip()
        if not cleaned:
            return StoreLookupResult(
                configured=self.is_configured,
                found=False,
                orders=[],
                error="Empty lookup query",
            )

        if self._mode == "unconfigured":
            return StoreLookupResult(configured=False, found=False, orders=[])

        if self._mode == "mongodb":
            return await asyncio.to_thread(
                self._lookup_mongodb_sync,
                cleaned,
                complaint_time_iso,
                requesting_user_id,
                verification_email.strip(),
            )

        if self._mode == "http_api":
            return await self._lookup_http_api(cleaned)

        return StoreLookupResult(
            configured=False,
            found=False,
            orders=[],
            error=f"Unsupported STORE_DB_MODE: {self._mode}",
        )

    def _build_order_record(
        self,
        order_id: str,
        customer_id: str,
        product_name: str,
        purchased_at: str,
        desc: str,
        status: str,
        complaint_dt: Optional[datetime],
        delivered_email: str = "",
        delivered_credentials: str = "",
        verified: bool = True,
        format_hint: str = "",
    ) -> OrderRecord:
        has_w, w_mins, w_details = parse_warranty_info(desc, product_name)
        expires_str = "غير محدد"
        expired_at_complaint: Optional[bool] = None

        purchased_dt = _parse_iso_dt(purchased_at)
        if has_w is False and (w_mins is None or w_mins == 0):
            expires_str = "بدون ضمان"
            expired_at_complaint = True
        elif purchased_dt is not None and w_mins is not None and w_mins > 0:
            exp_dt = purchased_dt + timedelta(minutes=w_mins)
            expires_str = exp_dt.isoformat()
            if complaint_dt is not None:
                expired_at_complaint = complaint_dt > exp_dt

        clean_desc = re.sub(r"<tg-emoji[^>]*>.*?</tg-emoji>", "", desc or "")
        clean_desc = re.sub(r"<[^>]+>", "", clean_desc)
        clean_desc = re.sub(r"\n{3,}", "\n\n", clean_desc).strip()[:1200]

        return OrderRecord(
            order_id=order_id,
            customer_id=customer_id,
            product_name=product_name,
            purchased_at=purchased_at,
            has_warranty=has_w,
            warranty_minutes=w_mins,
            warranty_expires_at=expires_str,
            warranty_expired_at_complaint=expired_at_complaint,
            warranty_details=w_details,
            status=status,
            delivered_email=delivered_email,
            delivered_credentials=delivered_credentials,
            verified=verified,
            format_hint=format_hint,
            product_description=clean_desc,
        )

    @staticmethod
    def _infer_format_hint(raw_delivery: Any) -> str:
        first_line = next((ln.strip() for ln in str(raw_delivery or "").splitlines() if ln.strip()), "")
        if not first_line:
            return ""
        if "|" in first_line:
            parts = [p.strip() for p in first_line.split("|") if p.strip()]
        else:
            protected = first_line.replace("https://", "https_SLASH_").replace("http://", "http_SLASH_")
            parts = [p.replace("https_SLASH_", "https://").replace("http_SLASH_", "http://").strip() for p in protected.split(":", 2) if p.strip()]
        if len(parts) >= 5 and "@" in parts[0] and "@" in parts[-1]:
            return "5 أجزاء: الأول إيميل، الثاني باسورد، الثالث Refresh Token، الرابع Client ID، والخامس/الأخير إيميل الاسترداد (يُنسخ في http://read.tmailmmo.qzz.io/recovery لاستلام كود التحقق)"
        if len(parts) == 4 and "@" in parts[0]:
            return "4 أجزاء: الأول إيميل، الثاني باسورد، الثالث Refresh Token، الرابع Client ID"
        if len(parts) >= 3 and "@" in parts[0]:
            third = parts[2].replace(" ", "")
            if parts[2].lower().startswith(("http://", "https://")):
                return "3 أجزاء: الأول إيميل، الثاني باسورد، الثالث موقع/رابط الـ OTP"
            if re.fullmatch(r"[A-Za-z2-7=]{12,}", third):
                return "3 أجزاء: الأول إيميل، الثاني باسورد، الثالث مفتاح 2FA السري (يُستخدم في https://2fa.live أو عبر أداة compute_totp_2fa)"
            return "3 أجزاء: الأول إيميل، الثاني باسورد، الثالث موقع/رابط الـ OTP أو مفتاح التحقق"
        if len(parts) == 2 and "@" in parts[0]:
            return "جزءان: الأول إيميل، الثاني باسورد"
        return ""

    @staticmethod
    def _extract_email_only(raw_delivery: Any) -> str:
        text = str(raw_delivery or "").strip()
        m = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
        return m.group(0) if m else ""

    def _lookup_mongodb_sync(
        self,
        query: str,
        complaint_time_iso: str = "",
        requesting_user_id: Optional[int] = None,
        verification_email: str = "",
    ) -> StoreLookupResult:
        try:
            db = self._get_mongo_db()
            complaint_dt = _parse_iso_dt(complaint_time_iso)
            user_id: Optional[int] = None

            if query.lstrip("-").isdigit():
                user_id = int(query)
            elif query.startswith("@") or not query.upper().startswith("ORD"):
                uname = query.lstrip("@")
                user_doc = db["users"].find_one(
                    {"username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}},
                    {"user_id": 1},
                )
                if user_doc and user_doc.get("user_id") is not None:
                    user_id = int(user_doc["user_id"])

            if (
                requesting_user_id is not None
                and user_id is not None
                and int(user_id) != int(requesting_user_id)
            ):
                return StoreLookupResult(
                    configured=True,
                    found=False,
                    orders=[],
                    error="لأسباب أمنية، ممنوع عرض طلبات أو معلومات حساب شخص آخر عبر اليوزر أو الـ ID. اطلب رقم الطلب (Order ID).",
                )

            or_filters: list[dict[str, Any]] = [{"order_id": query}]
            if ObjectId.is_valid(query):
                or_filters.append({"_id": ObjectId(query)})
            if user_id is not None:
                or_filters.append({"user_id": user_id})

            records: list[OrderRecord] = []
            product_cache: dict[str, dict[str, Any]] = {}

            def get_product(pid: Any) -> dict[str, Any]:
                key = str(pid or "")
                if not key:
                    return {}
                if key not in product_cache:
                    p = db["products"].find_one(
                        {"id": pid},
                        {"name_ar": 1, "name_en": 1, "desc_ar": 1, "desc_en": 1},
                    )
                    product_cache[key] = p or {}
                return product_cache[key]

            for doc in db["shop_orders"].find({"$or": or_filters}).sort("_id", -1).limit(5):
                prod = get_product(doc.get("product_id"))
                pname = str(
                    doc.get("product_name")
                    or prod.get("name_ar")
                    or prod.get("name_en")
                    or doc.get("product_id")
                    or ""
                )
                desc = str(prod.get("desc_ar") or prod.get("desc_en") or "")
                owner_uid = doc.get("user_id")
                is_owner = (
                    requesting_user_id is None
                    or (owner_uid is not None and int(owner_uid) == int(requesting_user_id))
                )
                records.append(
                    self._build_order_record(
                        order_id=str(doc.get("order_id") or doc.get("_id")),
                        customer_id=str(owner_uid or "") if is_owner else "",
                        product_name=pname,
                        purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                        desc=desc,
                        status=str(doc.get("status") or doc.get("delivery_status") or "unknown"),
                        complaint_dt=complaint_dt,
                        verified=is_owner,
                    )
                )

            if len(records) < 5:
                for doc in db["orders"].find({"$or": or_filters}).sort("_id", -1).limit(5 - len(records)):
                    prod = get_product(doc.get("product_id"))
                    pname = str(
                        prod.get("name_ar")
                        or prod.get("name_en")
                        or doc.get("product_id")
                        or ""
                    )
                    desc = str(prod.get("desc_ar") or prod.get("desc_en") or "")
                    owner_uid = doc.get("user_id")
                    deliv_email = self._extract_email_only(doc.get("code_delivered"))
                    email_ok = bool(
                        verification_email
                        and deliv_email
                        and verification_email.lower() == deliv_email.lower()
                    )
                    is_owner = (
                        requesting_user_id is None
                        or (owner_uid is not None and int(owner_uid) == int(requesting_user_id))
                    )
                    is_verified = is_owner or email_ok
                    creds = str(doc.get("code_delivered") or "")[:300] if is_verified else ""
                    records.append(
                        self._build_order_record(
                            order_id=str(doc.get("order_id") or doc.get("_id")),
                            customer_id=str(owner_uid or "") if is_verified else "",
                            product_name=pname,
                            purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                            desc=desc,
                            status="delivered" if doc.get("code_delivered") else "recorded",
                            complaint_dt=complaint_dt,
                            delivered_email=deliv_email if is_verified else "",
                            delivered_credentials=creds,
                            verified=is_verified,
                            format_hint=self._infer_format_hint(creds) if is_verified else "",
                        )
                    )

            def _join_codes(raw_codes: Any) -> str:
                if isinstance(raw_codes, list):
                    return "\n".join(str(c) for c in raw_codes if c is not None)
                return str(raw_codes or "")

            if len(records) < 5:
                api_filters: list[dict[str, Any]] = [{"order_id": query}]
                if ObjectId.is_valid(query):
                    api_filters.append({"_id": ObjectId(query)})
                if user_id is not None:
                    api_filters.append({"api_user_id": user_id})
                for doc in db["api_orders"].find({"$or": api_filters}).sort("_id", -1).limit(5 - len(records)):
                    prod = get_product(doc.get("product_id"))
                    pname = str(
                        doc.get("product_name")
                        or prod.get("name_ar")
                        or prod.get("name_en")
                        or doc.get("product_id")
                        or ""
                    )
                    desc = str(prod.get("desc_ar") or prod.get("desc_en") or "")
                    owner_uid = doc.get("api_user_id")
                    codes_str = _join_codes(doc.get("codes"))
                    deliv_email = self._extract_email_only(codes_str)
                    email_ok = bool(
                        verification_email
                        and deliv_email
                        and verification_email.lower() == deliv_email.lower()
                    )
                    is_owner = (
                        requesting_user_id is None
                        or (owner_uid is not None and int(owner_uid) == int(requesting_user_id))
                    )
                    is_verified = is_owner or email_ok
                    creds = codes_str[:300] if is_verified else ""
                    records.append(
                        self._build_order_record(
                            order_id=str(doc.get("order_id") or doc.get("_id")),
                            customer_id=str(owner_uid or "") if is_verified else "",
                            product_name=pname,
                            purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                            desc=desc,
                            status=str(doc.get("status") or ("delivered" if codes_str else "unknown")),
                            complaint_dt=complaint_dt,
                            delivered_email=deliv_email if is_verified else "",
                            delivered_credentials=creds,
                            verified=is_verified,
                            format_hint=self._infer_format_hint(creds) if is_verified else "",
                        )
                    )

            if len(records) < 5:
                ext_filters: list[dict[str, Any]] = [{"order_id": query}, {"ext_order_id": query}]
                if ObjectId.is_valid(query):
                    ext_filters.append({"_id": ObjectId(query)})
                if user_id is not None:
                    ext_filters.append({"user_id": user_id})
                for doc in db["ext_orders"].find({"$or": ext_filters}).sort("_id", -1).limit(5 - len(records)):
                    owner_uid = doc.get("user_id")
                    codes_str = _join_codes(doc.get("codes"))
                    deliv_email = self._extract_email_only(codes_str)
                    email_ok = bool(
                        verification_email
                        and deliv_email
                        and verification_email.lower() == deliv_email.lower()
                    )
                    is_owner = (
                        requesting_user_id is None
                        or (owner_uid is not None and int(owner_uid) == int(requesting_user_id))
                    )
                    is_verified = is_owner or email_ok
                    creds = codes_str[:300] if is_verified else ""
                    pname = str(doc.get("product_name") or doc.get("ext_product_id") or "")
                    ext_desc = ""
                    ext_pid = str(doc.get("ext_product_id") or "").strip()
                    ep = None
                    if ext_pid and ObjectId.is_valid(ext_pid):
                        ep = db["ext_products"].find_one(
                            {"_id": ObjectId(ext_pid)},
                            {"desc_ar": 1, "desc_en": 1, "desc": 1},
                        )
                    if ep is None and (ext_pid or pname):
                        or_q: list[dict[str, Any]] = []
                        if ext_pid:
                            or_q.append({"ext_id": ext_pid})
                        if pname:
                            or_q.append({"name": pname})
                        if or_q:
                            ep = db["ext_products"].find_one(
                                {"$or": or_q},
                                {"desc_ar": 1, "desc_en": 1, "desc": 1},
                            )
                    if ep:
                        ext_desc = str(ep.get("desc_ar") or ep.get("desc_en") or ep.get("desc") or "")
                    records.append(
                        self._build_order_record(
                            order_id=str(doc.get("order_id") or doc.get("ext_order_id") or doc.get("_id")),
                            customer_id=str(owner_uid or "") if is_verified else "",
                            product_name=pname,
                            purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                            desc=ext_desc,
                            status=str(doc.get("status") or "unknown"),
                            complaint_dt=complaint_dt,
                            delivered_email=deliv_email if is_verified else "",
                            delivered_credentials=creds,
                            verified=is_verified,
                            format_hint=self._infer_format_hint(creds) if is_verified else "",
                        )
                    )

            return StoreLookupResult(
                configured=True,
                found=len(records) > 0,
                orders=records,
            )
        except Exception as exc:
            return StoreLookupResult(
                configured=True,
                found=False,
                orders=[],
                error=f"MongoDB lookup failed: {exc}",
            )

    async def search_products(
        self, query: str, only_in_stock: bool = False
    ) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {"configured": False, "products": []}
        return await asyncio.to_thread(
            self._search_products_sync, query.strip(), only_in_stock
        )

    def _search_products_sync(
        self, query: str, only_in_stock: bool = False
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            filt: dict[str, Any] = {"is_hidden": {"$ne": True}}
            if query:
                rx = {"$regex": re.escape(query), "$options": "i"}
                filt["$or"] = [{"name_ar": rx}, {"name_en": rx}, {"desc_ar": rx}, {"desc_en": rx}]

            def _clean_desc(raw: Any) -> str:
                txt = re.sub(r"<tg-emoji[^>]*>.*?</tg-emoji>", "", str(raw or ""))
                txt = re.sub(r"<[^>]+>", "", txt)
                return txt.strip()[:2000]

            items = []
            for p in db["products"].find(
                filt,
                {
                    "id": 1,
                    "name_ar": 1,
                    "name_en": 1,
                    "price": 1,
                    "cost": 1,
                    "is_manual": 1,
                    "desc_ar": 1,
                    "desc_en": 1,
                },
            ).limit(25):
                pid = p.get("id")
                is_manual = bool(p.get("is_manual"))
                stock_count = db["product_stock"].count_documents(
                    {"product_id": {"$in": [pid, str(pid)]}, "is_sold": {"$ne": True}}
                )
                in_stock = is_manual or stock_count > 0
                if only_in_stock and not in_stock:
                    continue
                items.append(
                    {
                        "source": "products",
                        "id": str(pid or ""),
                        "name_ar": str(p.get("name_ar") or ""),
                        "name_en": str(p.get("name_en") or ""),
                        "price_usd": p.get("price"),
                        "internal_cost_usd": p.get("cost"),
                        "in_stock": in_stock,
                        "stock_count": "manual" if is_manual else stock_count,
                        "product_url": f"https://larastock.store/p/{quote(str(pid), safe='')}",
                        "desc_ar": _clean_desc(p.get("desc_ar")),
                        "desc_en": _clean_desc(p.get("desc_en")),
                    }
                )
                if len(items) >= 10:
                    break

            if len(items) < 10:
                ext_filt: dict[str, Any] = {"hidden": {"$ne": True}}
                if query:
                    rx = {"$regex": re.escape(query), "$options": "i"}
                    ext_filt["$or"] = [{"name": rx}, {"desc": rx}, {"desc_ar": rx}, {"desc_en": rx}]
                for ep in db["ext_products"].find(
                    ext_filt,
                    {"ext_id": 1, "name": 1, "desc": 1, "desc_ar": 1, "desc_en": 1, "sell_price": 1, "base_price": 1, "stock": 1, "unlimited": 1},
                ).limit(25):
                    ep_unlimited = bool(ep.get("unlimited"))
                    ep_stock = ep.get("stock")
                    ep_in_stock = ep_unlimited or (int(ep_stock) > 0 if isinstance(ep_stock, (int, float)) else True)
                    if only_in_stock and not ep_in_stock:
                        continue
                    items.append(
                        {
                            "source": "ext_products",
                            "id": str(ep.get("ext_id") or ep.get("_id") or ""),
                            "name_ar": str(ep.get("name") or ""),
                            "name_en": str(ep.get("name") or ""),
                            "price_usd": ep.get("sell_price"),
                            "internal_cost_usd": ep.get("base_price"),
                            "in_stock": ep_in_stock,
                            "stock_count": "unlimited" if ep_unlimited else (int(ep_stock) if isinstance(ep_stock, (int, float)) else "api_on_demand"),
                            "product_url": "https://larastock.store",
                            "desc_ar": _clean_desc(ep.get("desc_ar") or ep.get("desc")),
                            "desc_en": _clean_desc(ep.get("desc_en") or ep.get("desc")),
                        }
                    )
                    if len(items) >= 10:
                        break
            return {"configured": True, "count": len(items), "products": items}
        except Exception as exc:
            return {"configured": True, "error": str(exc), "products": []}

    async def get_catalog_snapshot(self, max_items: int = 28) -> str:
        """Build a compact non-secret snapshot of visible products & AI plans currently sold."""
        if self._mode != "mongodb":
            return ""
        return await asyncio.to_thread(self._get_catalog_snapshot_sync, max_items)

    def _get_catalog_snapshot_sync(self, max_items: int = 28) -> str:
        try:
            db = self._get_mongo_db()
            lines: list[str] = []
            for p in db["products"].find(
                {"is_hidden": {"$ne": True}},
                {"id": 1, "name_ar": 1, "name_en": 1, "price": 1, "is_manual": 1},
            ).sort("_id", -1).limit(14):
                pid = p.get("id")
                name = str(p.get("name_en") or p.get("name_ar") or pid or "").strip()
                if not name:
                    continue
                cnt = db["product_stock"].count_documents(
                    {"product_id": {"$in": [pid, str(pid)]}, "is_sold": {"$ne": True}}
                )
                avail = "متوفر" if (p.get("is_manual") or cnt > 0) else "نفد"
                lines.append(f"- {name} (${p.get('price', '?')}, {avail})")
            for ep in db["ext_products"].find(
                {"hidden": {"$ne": True}},
                {"name": 1, "sell_price": 1, "stock": 1, "unlimited": 1},
            ).sort("_id", -1).limit(max(6, max_items - len(lines))):
                nm = str(ep.get("name") or "").strip()
                if not nm:
                    continue
                st = "متوفر" if (ep.get("unlimited") or ep.get("stock") is None or int(ep.get("stock") or 0) > 0) else "نفد"
                lines.append(f"- {nm} (${ep.get('sell_price', '?')}, {st})")
            for cp in db["cgpt_products"].find(
                {"is_hidden": {"$ne": True}},
                {"name": 1, "price": 1},
            ).limit(5):
                nm = str(cp.get("name") or "").strip()
                if nm:
                    lines.append(f"- {nm} (${cp.get('price', '?')}, ChatGPT)")
            return "\n".join(lines[:max_items])
        except Exception:
            return ""

    async def get_store_info(
        self, user_query: str = "", requesting_user_id: Optional[int] = None
    ) -> dict[str, Any]:
        """Read non-secret live store settings, announcements, and optional customer profile from MongoDB."""
        if self._mode != "mongodb":
            return {"configured": False}
        return await asyncio.to_thread(
            self._get_store_info_sync, user_query.strip(), requesting_user_id
        )

    def _get_store_info_sync(
        self, user_query: str = "", requesting_user_id: Optional[int] = None
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            secret_words = ("key", "secret", "token", "pass", "session", "priv")
            public_settings: dict[str, Any] = {}
            for s in db["settings"].find({}, {"key": 1, "value": 1}).limit(60):
                k = str(s.get("key") or "")
                if not k or any(w in k.lower() for w in secret_words):
                    continue
                val = s.get("value")
                if isinstance(val, (str, int, float, bool)):
                    public_settings[k] = str(val)[:400]
                elif isinstance(val, dict):
                    public_settings[k] = str(val)[:400]

            customer_info = None
            if user_query:
                u_filt: dict[str, Any]
                if user_query.lstrip("-").isdigit():
                    u_filt = {"user_id": int(user_query)}
                else:
                    uname = user_query.lstrip("@")
                    u_filt = {"username": {"$regex": f"^{re.escape(uname)}$", "$options": "i"}}
                u = db["users"].find_one(
                    u_filt,
                    {"user_id": 1, "username": 1, "name": 1, "balance": 1, "lang": 1, "created_at": 1, "ref_v2_earned": 1},
                )
                if u:
                    uid = u.get("user_id")
                    if (
                        requesting_user_id is not None
                        and uid is not None
                        and int(uid) != int(requesting_user_id)
                    ):
                        customer_info = {
                            "privacy_blocked": True,
                            "message": "ممنوع عرض بيانات أو رصيد حساب شخص آخر عبر اليوزر أو الـ ID. اطلب رقم الطلب (Order ID) فقط.",
                        }
                    else:
                        recent_deps = [
                            {
                                "pending_id": str(d.get("pending_id") or ""),
                                "coin": str(d.get("coin") or ""),
                                "amount_usd": d.get("unique_amount_usd") or d.get("base_amount_usd"),
                                "status": str(d.get("status") or ""),
                                "created_at": _format_ts(d.get("created_at"), d.get("_id")),
                            }
                            for d in db["pending_deposits"].find({"user_id": uid}).sort("_id", -1).limit(3)
                        ]
                        recent_canva_jobs = [
                            {
                                "order_id": str(j.get("order_id") or ""),
                                "product_name": str(j.get("product_name") or ""),
                                "email": str(j.get("email") or ""),
                                "status": str(j.get("status") or ""),
                                "error": str(j.get("error") or ""),
                                "created_at": _format_ts(j.get("created_at"), j.get("_id")),
                            }
                            for j in db["canva_invite_jobs"].find({"user_id": uid}).sort("_id", -1).limit(3)
                        ]
                        customer_info = {
                            "user_id": uid,
                            "username": u.get("username"),
                            "name": u.get("name"),
                            "balance_usd": u.get("balance"),
                            "lang": u.get("lang"),
                            "joined_at": _format_ts(u.get("created_at"), u.get("_id")),
                            "referral_earned_usd": u.get("ref_v2_earned"),
                            "recent_pending_deposits": recent_deps,
                            "recent_canva_invite_jobs": recent_canva_jobs,
                        }

            return {
                "configured": True,
                "store_url": "https://larastock.store",
                "public_settings": public_settings,
                "customer_info": customer_info,
            }
        except Exception as exc:
            return {"configured": True, "error": str(exc)}

    async def inspect_url(self, url: str) -> dict[str, Any]:
        ok, host_or_err = _is_safe_public_url(url)
        if not ok:
            return {"safe_to_fetch": False, "reason": host_or_err}

        host = host_or_err
        official_store_hosts = {"larastock.store", "www.larastock.store"}
        suspicious_impersonation = (
            "lara" in host and host not in official_store_hosts and not host.endswith(".larastock.store")
        )
        try:
            resp = await self._http.get(url, follow_redirects=True)
            final_url = str(resp.url)
            content_type = resp.headers.get("content-type", "")
            raw_text = resp.text[:32_000]
            if "html" in content_type.lower():
                parser = _TextExtractor()
                parser.feed(raw_text)
                title = parser.title
                summary = " ".join(parser.parts)[:1500]
            else:
                title = ""
                summary = raw_text[:1500]
            return {
                "safe_to_fetch": True,
                "status_code": resp.status_code,
                "final_url": final_url,
                "host": host,
                "possible_fake_store_link": suspicious_impersonation,
                "title": title,
                "content_preview": summary,
            }
        except Exception as exc:
            return {
                "safe_to_fetch": True,
                "host": host,
                "possible_fake_store_link": suspicious_impersonation,
                "error": f"تعذر فتح الرابط: {exc}",
            }

    async def lookup_transaction(
        self, tx_query: str, claiming_user_id: Optional[int] = None
    ) -> dict[str, Any]:
        cleaned = tx_query.strip()
        if not cleaned:
            return {"configured": self.is_configured, "found": False, "error": "Empty TXID"}
        if self._mode != "mongodb":
            return {
                "configured": False,
                "found": False,
                "message": "فحص TXID متاح فقط عند الربط مع MongoDB.",
            }
        return await asyncio.to_thread(
            self._lookup_transaction_sync, cleaned, claiming_user_id
        )

    def _lookup_transaction_sync(
        self, tx_query: str, claiming_user_id: Optional[int]
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            matches: list[dict[str, Any]] = []
            impersonation_alert = False

            def _user_handle(uid: Any) -> str:
                if uid is None:
                    return ""
                u = db["users"].find_one({"user_id": uid}, {"username": 1})
                return f"@{u['username']}" if u and u.get("username") else ""

            def _record(
                source: str,
                tx_id: str,
                owner_uid: Any,
                amount: Any,
                coin: Any,
                status: str,
                ts: str,
            ) -> None:
                nonlocal impersonation_alert
                mismatch = (
                    claiming_user_id is not None
                    and owner_uid is not None
                    and int(owner_uid) != int(claiming_user_id)
                )
                if mismatch:
                    impersonation_alert = True
                matches.append(
                    {
                        "source": source,
                        "tx_id": tx_id,
                        "owner_user_id": owner_uid,
                        "owner_username": _user_handle(owner_uid),
                        "amount": str(amount or ""),
                        "coin_or_method": str(coin or ""),
                        "status": status,
                        "timestamp": ts,
                        "owner_mismatch_with_current_customer": mismatch,
                    }
                )

            tx_no_0x = tx_query[2:] if tx_query.lower().startswith("0x") else tx_query
            tx_with_0x = tx_query if tx_query.lower().startswith("0x") else f"0x{tx_query}"
            tx_norm = _normalize_tx_id(tx_query)
            tx_variants = list(
                dict.fromkeys([tx_query, tx_norm, tx_no_0x, tx_with_0x, tx_no_0x.lower(), tx_with_0x.lower()])
            )
            tx_in = {"$in": tx_variants}
            already_credited = False
            tail = tx_norm[-20:] if len(tx_norm) > 20 else tx_norm
            tail_rx = {"$regex": re.escape(tail), "$options": "i"} if len(tail) >= 10 else None

            used_q: list[dict[str, Any]] = [{"transaction_id": tx_in}, {"display_transaction_id": tx_in}]
            if tail_rx:
                used_q.extend([{"transaction_id": tail_rx}, {"remark": tail_rx}])
            seen_used: set[str] = set()
            for doc in db["used_transactions"].find({"$or": used_q}).limit(6):
                did = str(doc.get("_id") or doc.get("transaction_id"))
                if did in seen_used:
                    continue
                seen_used.add(did)
                already_credited = True
                adm_by = doc.get("manual_assigned_by") or doc.get("by_admin")
                st_lbl = f"credited_by_admin({adm_by})" if adm_by else "credited/used"
                _record(
                    "used_transactions",
                    str(doc.get("display_transaction_id") or doc.get("transaction_id") or tx_query),
                    doc.get("user_id"),
                    doc.get("amount"),
                    doc.get("method"),
                    st_lbl,
                    _format_ts(doc.get("created_at") or doc.get("used_at"), doc.get("_id")),
                )

            for doc in db["claimed_hashes"].find({"transaction_id": tx_in}).limit(5):
                _record(
                    "claimed_hashes",
                    str(doc.get("transaction_id") or tx_query),
                    doc.get("user_id"),
                    "",
                    "in_progress_claim",
                    "claimed_in_bot",
                    _format_ts(doc.get("created_at"), doc.get("_id")),
                )

            bl_q: list[dict[str, Any]] = [{"note": tx_query}]
            if tail_rx:
                bl_q.append({"note": tail_rx})
            for doc in db["balance_logs"].find({"$or": bl_q}).limit(5):
                already_credited = True
                _record(
                    "balance_logs",
                    str(doc.get("note") or tx_query)[:80],
                    doc.get("user_id"),
                    doc.get("amount"),
                    f"Admin Balance Log ({doc.get('type', 'manual')}, admin={doc.get('by_admin', '?')})",
                    "credited_in_balance_logs",
                    _format_ts(doc.get("date"), doc.get("_id")),
                )

            for doc in db["onchain_claims"].find({"tx": tx_in}).limit(5):
                is_done = str(doc.get("done") or "").lower() in ("true", "1") or doc.get("done") is True
                if is_done:
                    already_credited = True
                _record(
                    "onchain_claims",
                    str(doc.get("tx") or tx_query),
                    doc.get("user_id"),
                    doc.get("amount"),
                    f"{doc.get('chain', '')} {doc.get('token', '')}".strip(),
                    f"completed_by_admin({doc.get('done_by', '')})" if is_done else "pending_claim",
                    _format_ts(doc.get("at"), doc.get("_id")),
                )

            for doc in db["wrong_net_deposits"].find(
                {"$or": [{"tx": tx_in}, {"tx_raw": tx_in}, {"pending_id": tx_in}]}
            ).limit(5):
                _record(
                    "wrong_net_deposits",
                    str(doc.get("tx") or doc.get("tx_raw") or tx_query),
                    doc.get("user_id"),
                    doc.get("amount"),
                    f"sent={doc.get('chain','')} / want={doc.get('want','')}",
                    str(doc.get("status") or "wrong_network"),
                    _format_ts(doc.get("at"), doc.get("_id")),
                )

            for doc in db["wrong_amount_deposits"].find({"tx_id": tx_in}).limit(5):
                _record(
                    "wrong_amount_deposits",
                    str(doc.get("tx_id") or tx_query),
                    doc.get("user_id"),
                    f"received={doc.get('received_amount','')} / expected={doc.get('expected_amount','')}",
                    doc.get("coin"),
                    str(doc.get("status") or "wrong_amount"),
                    _format_ts(doc.get("timestamp"), doc.get("_id")),
                )

            for doc in db["pending_deposits"].find(
                {"$or": [{"pending_id": tx_in}, {"tx_id_detected": tx_in}]}
            ).limit(3):
                p_st = str(doc.get("status") or "pending").lower()
                if p_st in ("completed", "approved"):
                    already_credited = True
                _record(
                    "pending_deposits",
                    str(doc.get("pending_id") or tx_query),
                    doc.get("user_id"),
                    doc.get("credited_amount_usd") or doc.get("unique_amount_usd") or doc.get("base_amount_usd"),
                    doc.get("coin"),
                    p_st,
                    _format_ts(doc.get("completed_at") or doc.get("created_at"), doc.get("_id")),
                )

            for doc in db["ai_deposit_ops"].find({"$or": [{"tx_id": tx_in}, {"norm_tx": tx_norm}]}).limit(3):
                op_st = str(doc.get("status") or "")
                if op_st in ("credited", "fallback_credited", "already_credited"):
                    already_credited = True
                _record(
                    "ai_deposit_ops",
                    str(doc.get("tx_id") or tx_query),
                    doc.get("target_user_id"),
                    doc.get("amount_usd"),
                    doc.get("method_label") or "ai_bot_credit",
                    op_st,
                    _format_ts(doc.get("updated_at") or doc.get("created_at"), doc.get("_id")),
                )

            for doc in db["ai_tx_claims"].find({"tx_id": tx_in}).limit(3):
                _record(
                    "ai_tx_claims",
                    str(doc.get("tx_id") or tx_query),
                    doc.get("claiming_user_id"),
                    "",
                    "reserved_claim",
                    str(doc.get("status") or "reserved_for_review"),
                    _format_ts(doc.get("created_at"), doc.get("_id")),
                )

            wallets = _get_store_wallets(db)
            onchain_check = self._verify_onchain_public_sync(tx_query, wallets)
            invalid_or_not_found = bool(onchain_check.get("definitely_invalid_or_missing"))

            # Never reserve unclaimed non-ours/unconfirmed TXs blindly; reserve only valid/unclaimed for audit
            if not matches and claiming_user_id is not None and not invalid_or_not_found:
                db["ai_tx_claims"].update_one(
                    {"tx_id": tx_in},
                    {
                        "$setOnInsert": {
                            "tx_id": tx_query,
                            "claiming_user_id": int(claiming_user_id),
                            "status": "reserved_for_review",
                            "onchain": onchain_check,
                            "created_at": datetime.now(timezone.utc).isoformat(),
                        }
                    },
                    upsert=True,
                )

            user_ledger: dict[str, Any] = {}
            if claiming_user_id is not None:
                user_ledger = self._get_customer_ledger_summary_sync(db, int(claiming_user_id))

            return {
                "configured": True,
                "found": len(matches) > 0,
                "already_credited": already_credited,
                "claiming_user_id": claiming_user_id,
                "impersonation_alert": impersonation_alert,
                "invalid_or_not_found_txid": invalid_or_not_found,
                "matches": matches,
                "onchain_check": onchain_check,
                "claiming_user_ledger": user_ledger,
                "reserved_in_db": not matches and claiming_user_id is not None and not invalid_or_not_found,
            }
        except Exception as exc:
            return {
                "configured": True,
                "found": False,
                "error": f"TXID lookup failed: {exc}",
            }

    @staticmethod
    def _verify_onchain_public_sync(tx_query: str, wallets: dict[str, set[str]]) -> dict[str, Any]:
        """Inspect public EVM/TRON/LTC/TON explorers returning exact amount and whether recipient is ours."""
        tx_q = (tx_query or "").strip()
        tx_no_0x = tx_q[2:] if tx_q.lower().startswith("0x") else tx_q
        tx_with_0x = tx_q if tx_q.lower().startswith("0x") else f"0x{tx_q}"
        transfer_sig = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

        if tx_q.lower().startswith("0x"):
            if len(tx_q) != 66 or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_q):
                return {"chain": "EVM", "confirmed": False, "definitely_invalid_or_missing": True, "note": "طول الـ TXID غير صحيح"}
            with httpx.Client(timeout=6.0) as rpc:
                for ch_name, (rpc_url, contracts) in _EVM_PUBLIC_RPCS.items():
                    try:
                        r = rpc.post(
                            rpc_url,
                            json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_with_0x.lower()]},
                        )
                        data = r.json().get("result")
                        if not isinstance(data, dict):
                            continue
                        confirmed = str(data.get("status") or "").lower() == "0x1"
                        blk = int(data.get("blockNumber", "0x0"), 16)
                        best_our = None
                        best_any = None
                        for lg in data.get("logs") or []:
                            topics = lg.get("topics") or []
                            if len(topics) < 3 or str(topics[0]).lower() != transfer_sig:
                                continue
                            c_addr = str(lg.get("address") or "").lower()
                            to_addr = ("0x" + str(topics[2])[-40:]).lower()
                            meta = contracts.get(c_addr)
                            token_sym, decimals = meta if meta else ("TOKEN", 18)
                            try:
                                raw_val = int(str(lg.get("data") or "0x0"), 16)
                                amt_val = round(raw_val / (10**decimals), 6) if meta else 0.0
                            except Exception:
                                amt_val = 0.0
                            is_ours = to_addr in wallets.get("evm", set())
                            rec = {
                                "chain": ch_name.upper(),
                                "token": token_sym,
                                "amount_usd": amt_val if token_sym in ("USDT", "USDC") else 0.0,
                                "confirmed": confirmed,
                                "block_number": blk,
                                "actual_recipient_wallet": to_addr,
                                "ours": is_ours,
                                "token_contract": c_addr,
                            }
                            if is_ours and (best_our is None or rec["amount_usd"] > best_our["amount_usd"]):
                                best_our = rec
                            if best_any is None:
                                best_any = rec
                        if best_our:
                            return best_our
                        if best_any:
                            return best_any
                        return {
                            "chain": ch_name.upper(),
                            "confirmed": confirmed,
                            "block_number": blk,
                            "actual_recipient_wallet": str(data.get("to") or ""),
                            "ours": str(data.get("to") or "").lower() in wallets.get("evm", set()),
                            "amount_usd": 0.0,
                        }
                    except Exception:
                        continue
            return {"chain": "EVM", "confirmed": False, "definitely_invalid_or_missing": True, "note": "not found on public EVM chains"}

        if re.fullmatch(r"[0-9a-fA-F]{64}", tx_no_0x):
            with httpx.Client(timeout=6.0) as rpc:
                try:
                    ts = rpc.get("https://apilist.tronscanapi.com/api/transaction-info", params={"hash": tx_no_0x})
                    if ts.status_code == 200:
                        tj = ts.json()
                        if isinstance(tj, dict) and (tj.get("hash") or tj.get("contractRet")):
                            confirmed = bool(tj.get("confirmed", True)) and str(tj.get("contractRet") or "SUCCESS").upper() == "SUCCESS"
                            trc = tj.get("trc20TransferInfo") or []
                            if isinstance(trc, dict):
                                trc = [trc]
                            for t in trc:
                                if str(t.get("contract_address") or "").lower() == _TRON_USDT_CONTRACT.lower():
                                    dec = int(t.get("decimals") or 6)
                                    amt = round(int(t.get("amount_str") or t.get("amount") or 0) / (10**dec), 6)
                                    to_addr = str(t.get("to_address") or "")
                                    return {
                                        "chain": "TRON (TRC20)",
                                        "token": "USDT",
                                        "amount_usd": amt,
                                        "confirmed": confirmed,
                                        "actual_recipient_wallet": to_addr,
                                        "ours": to_addr in wallets.get("trc20", set()),
                                    }
                            return {"chain": "TRON", "confirmed": confirmed, "ours": False, "amount_usd": 0.0, "note": "non-USDT TRON tx"}
                except Exception:
                    pass
                try:
                    ltc_r = rpc.get(f"https://litecoinspace.org/api/tx/{tx_no_0x}")
                    if ltc_r.status_code == 200:
                        ld = ltc_r.json()
                        if isinstance(ld, dict) and ld.get("txid"):
                            rec_ltc = 0.0
                            for vo in ld.get("vout") or []:
                                if vo.get("scriptpubkey_address") in wallets.get("ltc", set()):
                                    rec_ltc += float(vo.get("value") or 0) / 1e8
                            return {
                                "chain": "LTC",
                                "token": "LTC",
                                "crypto_amount": round(rec_ltc, 8),
                                "confirmed": bool((ld.get("status") or {}).get("confirmed")),
                                "ours": rec_ltc > 0,
                                "needs_bot_price_lookup": rec_ltc > 0,
                            }
                except Exception:
                    pass
                try:
                    ton_r = rpc.get(f"https://tonapi.io/v2/blockchain/transactions/{tx_no_0x}")
                    if ton_r.status_code == 200:
                        td = ton_r.json()
                        if isinstance(td, dict) and td.get("hash"):
                            return {
                                "chain": "TON",
                                "token": "TON",
                                "confirmed": bool(td.get("success", True)),
                                "needs_bot_price_lookup": True,
                            }
                except Exception:
                    pass
            return {"chain": "TRON/LTC/TON", "confirmed": False, "note": "not found on TRON/LTC public APIs; delegate to Bot API"}

        return {"chain": "OFFCHAIN_OR_PAY", "note": "Binance Pay / Bybit / Order ID — verify via Bot API"}

    @staticmethod
    def _get_customer_ledger_summary_sync(db: Any, user_id: int) -> dict[str, Any]:
        u = db["users"].find_one({"user_id": _uid_query(user_id)}, {"user_id": 1, "username": 1, "balance": 1, "lang": 1}) or {}
        deposits: list[dict[str, Any]] = []
        for d in db["used_transactions"].find({"user_id": _uid_query(user_id)}).sort("_id", -1).limit(5):
            deposits.append(
                {
                    "tx": str(d.get("display_transaction_id") or d.get("transaction_id") or "")[:40],
                    "amount": d.get("amount"),
                    "method": d.get("method"),
                    "at": _format_ts(d.get("created_at") or d.get("used_at"), d.get("_id")),
                    "admin": d.get("manual_assigned_by") or d.get("by_admin"),
                }
            )
        admin_logs: list[dict[str, Any]] = []
        for lg in db["balance_logs"].find(
            {"user_id": _uid_query(user_id), "type": {"$in": ["manual", "compensation", "deposit", "admin"]}}
        ).sort("_id", -1).limit(5):
            admin_logs.append(
                {
                    "type": lg.get("type"),
                    "amount": lg.get("amount"),
                    "new_balance": lg.get("new_balance"),
                    "note": str(lg.get("note") or "")[:80],
                    "by_admin": lg.get("by_admin"),
                    "at": _format_ts(lg.get("date"), lg.get("_id")),
                }
            )
        orders_cnt = db["orders"].count_documents({"user_id": _uid_query(user_id)}) + db["ext_orders"].count_documents({"user_id": _uid_query(user_id)})
        return {
            "user_found": bool(u),
            "bot_balance_usd": u.get("balance", 0),
            "recent_credited_txs": deposits,
            "recent_balance_logs": admin_logs,
            "total_orders": orders_cnt,
        }

    async def get_customer_financial_and_ticket_context(self, user_id: int) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {}
        return await asyncio.to_thread(self._get_customer_context_sync, int(user_id))

    def _get_customer_context_sync(self, user_id: int) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            ac = db["ai_customers"].find_one(
                {"user_id": int(user_id)},
                {
                    "wallet_proof_at": 1,
                    "bot_user_id": 1,
                    "known_tx_ids": 1,
                    "proof_media_msg_ids": 1,
                    "last_proof_media_at": 1,
                    "owner_notes": 1,
                    "is_supplier": 1,
                    "full_name": 1,
                    "username": 1,
                },
            ) or {}
            linked_uid = int(ac.get("bot_user_id") or user_id)
            ledger = self._get_customer_ledger_summary_sync(db, linked_uid)
            tickets: list[dict[str, Any]] = []
            for t in db["ai_replacement_tickets"].find({"customer_user_id": _uid_query(user_id)}).sort("_id", -1).limit(5):
                tickets.append(
                    {
                        "ticket_id": str(t.get("_id")),
                        "order_id": str(t.get("order_id") or ""),
                        "product_name": str(t.get("product_name") or ""),
                        "status": str(t.get("status") or ""),
                        "refunded_amount_usd": t.get("refunded_amount_usd"),
                        "proofs_forwarded_count": int(t.get("proofs_forwarded_count") or 0),
                        "updated_at": str(t.get("updated_at") or ""),
                    }
                )
            proof_ids = list(ac.get("proof_media_msg_ids") or [])
            return {
                "bot_user_id": linked_uid,
                "known_name": str(ac.get("full_name") or ""),
                "known_username": str(ac.get("username") or ""),
                "is_supplier": bool(ac.get("is_supplier")),
                "owner_notes": list(ac.get("owner_notes") or [])[-8:],
                "wallet_proof_uploaded_at": str(ac.get("wallet_proof_at") or ""),
                "proof_photos_count": len(proof_ids),
                "last_proof_media_at": str(ac.get("last_proof_media_at") or ""),
                "known_tx_ids": list(ac.get("known_tx_ids") or [])[-5:],
                **ledger,
                "replacement_tickets": tickets,
            }
        except Exception:
            return {}

    async def verify_and_credit_deposit(
        self,
        tx_id: str,
        target_bot_user_id: int,
        claiming_chat_id: int,
        wallet_proof_seen: bool = False,
        notes: str = "",
        wait_for_bot_seconds: float = 7.5,
    ) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {"ok": False, "error": "قاعدة البيانات غير متصلة."}
        return await asyncio.to_thread(
            self._verify_and_credit_deposit_sync,
            tx_id.strip(),
            int(target_bot_user_id),
            int(claiming_chat_id),
            bool(wallet_proof_seen),
            notes.strip(),
            wait_for_bot_seconds,
        )

    def _verify_and_credit_deposit_sync(
        self,
        tx_id: str,
        target_bot_user_id: int,
        claiming_chat_id: int,
        wallet_proof_seen: bool,
        notes: str,
        wait_for_bot_seconds: float,
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            if not tx_id or len(tx_id) < 6 or target_bot_user_id <= 0:
                return {"ok": False, "error": "بيانات غير مكتملة: يلزم TXID صالح ورقم ID حساب البوت الصحيح."}
            user_doc = db["users"].find_one({"user_id": _uid_query(target_bot_user_id)}, {"user_id": 1, "username": 1, "balance": 1, "is_banned": 1})
            if not user_doc:
                return {"ok": False, "error": f"لم يتم العثور على حساب بوت برقم ID `{target_bot_user_id}`. اطلب من العميل التأكد من دخوله للبوت (/start)."}
            if int(user_doc.get("is_banned") or 0) == 1:
                return {"ok": False, "error": f"الحساب `{target_bot_user_id}` محظور ولا يمكن إضافة رصيد له."}

            tx_check = self._lookup_transaction_sync(tx_id, claiming_user_id=claiming_chat_id)
            if tx_check.get("already_credited") or tx_check.get("impersonation_alert"):
                return {
                    "ok": False,
                    "already_credited": True,
                    "impersonation_alert": bool(tx_check.get("impersonation_alert")),
                    "matches": tx_check.get("matches") or [],
                    "target_user_balance": user_doc.get("balance", 0),
                    "error": "هذه المعاملة مضافة/مستخدمة مسبقاً! أبلغ العميل بتفاصيل الإضافة الموجودة في matches ولا تضفها مجدداً.",
                }

            ac = db["ai_customers"].find_one({"user_id": int(claiming_chat_id)}, {"wallet_proof_at": 1}) or {}
            has_proof = bool(wallet_proof_seen or ac.get("wallet_proof_at"))
            has_matching_pending = bool(
                db["pending_deposits"].find_one({"user_id": _uid_query(target_bot_user_id)})
            )
            if not has_proof and not has_matching_pending:
                return {
                    "ok": False,
                    "needs_wallet_screenshot": True,
                    "error": "لم يرسل العميل صورة المحفظة/التحويل بعد. اطلب منه أولاً إرسال صورة التحويل من المحفظة للمطابقة.",
                }

            onchain = tx_check.get("onchain_check") or {}
            if onchain.get("confirmed") is False and onchain.get("definitely_invalid_or_missing"):
                return {"ok": False, "error": "الـ TXID غير صحيح أو غير موجود على الشبكة؛ اطلب من العميل إرسال TXID الصحيح.", "onchain_check": onchain}
            if "ours" in onchain and onchain.get("ours") is False and onchain.get("confirmed") is True:
                return {"ok": False, "not_our_wallet": True, "error": "المعاملة مؤكدة لكنها أُرسلت إلى عنوان محفظة لا يخص متجرنا!", "onchain_check": onchain}

            norm_tx = _normalize_tx_id(tx_id)
            op_id = f"aop_{int(time.time() * 1000)}_{norm_tx[-8:]}"
            verified_amt = float(onchain.get("amount_usd") or 0.0) if (onchain.get("confirmed") and onchain.get("ours")) else 0.0
            method_label = f"On-chain ({onchain.get('chain', 'Crypto')}) (AI Support Verified)" if verified_amt >= 0.10 else "AI Support Payment Check"
            op_doc = {
                "_id": op_id,
                "tx_id": tx_id,
                "norm_tx": norm_tx,
                "target_user_id": int(target_bot_user_id),
                "claiming_chat_id": int(claiming_chat_id),
                "has_wallet_proof": has_proof,
                "notes": notes[:220],
                "verified_amount_usd": round(verified_amt, 4),
                "verified_ours": bool(onchain.get("ours")),
                "verified_confirmed": bool(onchain.get("confirmed")),
                "method_label": method_label,
                "status": "pending",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            db["ai_deposit_ops"].insert_one(op_doc)

            # Give bot.py bridge worker a short window to run native credit_user() + Binance/Bybit checks
            deadline = time.monotonic() + max(0.0, float(wait_for_bot_seconds))
            cur_doc = op_doc
            while time.monotonic() < deadline:
                latest = db["ai_deposit_ops"].find_one({"_id": op_id}) or cur_doc
                cur_doc = latest
                st = str(latest.get("status") or "")
                if st in ("credited", "already_credited", "not_found", "not_ours", "rejected"):
                    return {
                        "ok": st == "credited",
                        "status": st,
                        "handled_by": "lara_store_bot",
                        "amount_usd": latest.get("amount_usd"),
                        "new_balance": latest.get("new_balance"),
                        "target_user_id": int(target_bot_user_id),
                        "tx_id": tx_id,
                        "error": latest.get("error", ""),
                    }
                time.sleep(0.6)

            # Fallback only when on-chain proof is 100% confirmed & to our wallet (never invent amounts for Binance/Bybit)
            if verified_amt >= 0.10 and onchain.get("confirmed") is True and onchain.get("ours") is True:
                claimed = db["ai_deposit_ops"].find_one_and_update(
                    {"_id": op_id, "status": "pending"},
                    {"$set": {"status": "fallback_credited", "amount_usd": round(verified_amt, 4), "updated_at": datetime.now(timezone.utc).isoformat()}},
                    return_document=ReturnDocument.AFTER,
                )
                if not claimed:
                    latest = db["ai_deposit_ops"].find_one({"_id": op_id}) or {}
                    return {"ok": latest.get("status") == "credited", "status": latest.get("status"), "amount_usd": latest.get("amount_usd")}
                try:
                    db["used_transactions"].insert_one(
                        {
                            "transaction_id": norm_tx,
                            "display_transaction_id": tx_id,
                            "fingerprint": f"tx:{norm_tx}",
                            "amount": round(verified_amt, 4),
                            "user_id": int(target_bot_user_id),
                            "method": method_label,
                            "manual_assigned_by": "AI_SUPPORT",
                            "created_at": int(time.time()),
                        }
                    )
                except Exception:
                    return {"ok": False, "already_credited": True, "error": "هذه المعاملة مسجلة مسبقاً."}
                u_after = db["users"].find_one_and_update(
                    {"user_id": _uid_query(target_bot_user_id)},
                    {"$inc": {"balance": round(verified_amt, 4)}},
                    return_document=ReturnDocument.AFTER,
                ) or {}
                new_bal = round(float(u_after.get("balance") or verified_amt), 4)
                db["balance_logs"].insert_one(
                    {
                        "user_id": int(target_bot_user_id),
                        "type": "deposit",
                        "amount": round(verified_amt, 4),
                        "old_balance": round(new_bal - verified_amt, 4),
                        "new_balance": new_bal,
                        "balance_source": "ai_support_fallback",
                        "note": tx_id,
                        "by_admin": "AI_SUPPORT",
                        "date": datetime.now(timezone.utc),
                    }
                )
                db["pending_deposits"].update_many(
                    {"user_id": _uid_query(target_bot_user_id), "status": "pending"},
                    {"$set": {"status": "completed", "tx_id_detected": norm_tx, "credited_amount_usd": round(verified_amt, 4)}},
                )
                return {
                    "ok": True,
                    "status": "fallback_credited",
                    "handled_by": "support_fallback",
                    "needs_bot_notify": True,
                    "amount_usd": round(verified_amt, 4),
                    "new_balance": new_bal,
                    "target_user_id": int(target_bot_user_id),
                    "method_label": method_label,
                    "tx_id": tx_id,
                }

            db["ai_deposit_ops"].update_one({"_id": op_id, "status": "pending"}, {"$set": {"status": "needs_admin_check"}})
            return {
                "ok": False,
                "status": "needs_admin_check",
                "error": "تم استلام الإثبات والـ TXID ولكن يتطلب تأكيداً فورياً من إدارة البوت (مثل Binance Pay أو Bybit). سيتم تحويل الحالة للأدمن فوراً.",
                "needs_escalate": True,
            }
        except Exception as exc:
            return {"ok": False, "error": f"خطأ أثناء التحقق من الإيداع: {exc}"}

    @staticmethod
    def _resolve_order_supplier_sync(db: Any, order_id: str, customer_user_id: int) -> dict[str, Any]:
        """Resolve an order's store source, product, delivered item, warranty state, and exact supplier Telegram account."""
        oid = (order_id or "").strip()
        ord_doc = None
        source_col = ""
        for cname in ("ext_orders", "orders", "api_orders"):
            q: list[dict[str, Any]] = [{"order_id": oid}]
            if cname == "ext_orders":
                q.append({"ext_order_id": oid})
            if ObjectId.is_valid(oid):
                q.append({"_id": ObjectId(oid)})
            ord_doc = db[cname].find_one({"$or": q})
            if ord_doc:
                source_col = cname
                break
        if not ord_doc:
            return {"ok": False, "error": f"لم يتم العثور على الطلب `{oid}`."}

        sup_uname = ""
        sup_uid = 0
        store_name = "LARA STOCK"
        pname = str(ord_doc.get("product_name") or "")
        prod_id = str(ord_doc.get("product_id") or "")
        ext_oid = str(ord_doc.get("ext_order_id") or "")
        raw_codes = ord_doc.get("codes") if "codes" in ord_doc else ord_doc.get("code_delivered")
        delivered = "\n".join(str(x) for x in raw_codes) if isinstance(raw_codes, list) else str(raw_codes or "")

        if source_col == "ext_orders" and ord_doc.get("store_id"):
            st_filters: list[dict[str, Any]] = [{"_id": ord_doc["store_id"]}]
            if ObjectId.is_valid(str(ord_doc["store_id"])):
                st_filters.append({"_id": ObjectId(str(ord_doc["store_id"]))})
            st = db["ext_stores"].find_one({"$or": st_filters}) or {}
            store_name = str(st.get("name") or "API Store")
            sup_uname = str(st.get("support_username") or "").strip().lstrip("@")
            if not sup_uname:
                low_sn = store_name.lower().lstrip("@")
                for key_part, def_h in _STORE_DEFAULT_SUPPLIERS.items():
                    if key_part in low_sn:
                        sup_uname = def_h
                        break
                if not sup_uname and store_name.startswith("@"):
                    sup_uname = store_name.lstrip("@")
        else:
            pr: dict[str, Any] = {}
            if prod_id:
                pr = db["products"].find_one(
                    {"id": {"$in": [prod_id, int(prod_id)]} if prod_id.isdigit() else prod_id},
                    {"name_ar": 1, "name_en": 1, "supplier_username": 1, "supplier_user_id": 1},
                ) or {}
                if not pname:
                    pname = str(pr.get("name_en") or pr.get("name_ar") or prod_id)

            # Priority 1: Supplier pinned directly on the product document
            if pr.get("supplier_username") or pr.get("supplier_user_id"):
                sup_uname = str(pr.get("supplier_username") or "").strip().lstrip("@")
                try:
                    sup_uid = int(pr.get("supplier_user_id") or 0)
                except (TypeError, ValueError):
                    sup_uid = 0

            target_fams = _extract_product_families(pname)
            target_set = set(target_fams)
            low_p = pname.lower()

            # Priority 2: Structured supplier_directory (matched STRICTLY by product family or explicit keyword)
            cfg = db["ai_support_config"].find_one(
                {"_id": "main"}, {"admin_ai_rules": 1, "evolved_knowledge": 1, "supplier_directory": 1}
            ) or {}
            excluded_handles: set[str] = set()
            if not sup_uname and not sup_uid:
                best_score = 0
                for item in cfg.get("supplier_directory") or []:
                    if not isinstance(item, dict):
                        continue
                    uh = str(item.get("username") or "").strip().lstrip("@")
                    uid_i = int(item.get("user_id") or 0) if str(item.get("user_id") or "").lstrip("-").isdigit() else 0
                    if not uh and not uid_i:
                        continue
                    excl_fams = set(
                        _extract_product_families(" ".join(str(x) for x in (item.get("excluded_products") or [])))
                    )
                    note_pos, note_neg = _split_pos_neg_families(str(item.get("note") or ""))
                    excl_fams.update(note_neg)
                    if target_set & excl_fams:
                        if uh:
                            excluded_handles.add(uh.lower())
                        continue
                    raw_prods = [str(x).strip().lower() for x in (item.get("products") or []) if str(x).strip()]
                    entry_fams = set(_extract_product_families(" ".join(raw_prods))) | set(note_pos)
                    score = len(target_set & entry_fams) * 10
                    for tok in raw_prods:
                        if len(tok) >= 4 and tok in low_p:
                            score += 5
                    if score > best_score:
                        best_score = score
                        sup_uname = uh
                        sup_uid = uid_i

            # Priority 3: Admin rules & evolved knowledge (STRICTLY require product overlap in non-negated clause)
            if not sup_uname and not sup_uid and target_set:
                ek_texts = [
                    str(it.get("lesson") or "")
                    for it in (cfg.get("evolved_knowledge") or [])
                    if isinstance(it, dict)
                ]
                for rule_str in [*(str(x) for x in (cfg.get("admin_ai_rules") or [])), *ek_texts]:
                    if "@" not in rule_str:
                        continue
                    for clause in re.split(r"[.\n؛!]+", rule_str):
                        c = clause.strip()
                        if not c or "@" not in c:
                            continue
                        handles_in_c = [
                            h for h in re.findall(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]{4,})", c)
                            if h.lower() not in {"lara_v2", "larastock", "larastock_bot", "larastockbot"}
                        ]
                        if not handles_in_c:
                            continue
                        clause_fams = set(_extract_product_families(c))
                        if not (clause_fams & target_set):
                            continue
                        if _NEGATED_RULE_RX.search(c):
                            for h in handles_in_c:
                                excluded_handles.add(h.lower())
                            continue
                        cand = handles_in_c[-1]
                        if cand.lower() not in excluded_handles:
                            sup_uname = cand
                            break
                    if sup_uname:
                        break

        if sup_uname and not sup_uid:
            rx = {"$regex": f"^{re.escape(sup_uname)}$", "$options": "i"}
            for col in ("ai_customers", "users"):
                u_s = db[col].find_one({"username": rx}, {"user_id": 1, "username": 1})
                if u_s and u_s.get("user_id"):
                    sup_uid = int(u_s["user_id"])
                    sup_uname = str(u_s.get("username") or sup_uname).lstrip("@")
                    break

        return {
            "ok": True,
            "source_collection": source_col,
            "order_id": str(ord_doc.get("order_id") or oid),
            "ext_order_id": ext_oid,
            "product_id": prod_id,
            "product_name": pname,
            "delivered_item": delivered[:220],
            "store_name": store_name,
            "supplier_username": sup_uname,
            "supplier_user_id": sup_uid,
        }

    async def request_supplier_replacement(
        self,
        order_id: str,
        customer_user_id: int,
        issue_summary: str,
        customer_lang: str = "Arabic",
    ) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {"ok": False, "error": "قاعدة البيانات غير متصلة."}
        return await asyncio.to_thread(
            self._request_supplier_replacement_sync,
            order_id.strip(),
            int(customer_user_id),
            issue_summary.strip(),
            customer_lang,
        )

    def _request_supplier_replacement_sync(
        self,
        order_id: str,
        customer_user_id: int,
        issue_summary: str,
        customer_lang: str,
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            now_iso = datetime.now(timezone.utc).isoformat()
            lookup = self._lookup_mongodb_sync(order_id, complaint_time_iso=now_iso, requesting_user_id=customer_user_id, verification_email="")
            matched = next((o for o in lookup.orders if o.order_id.lower() == order_id.lower()), None) or (lookup.orders[0] if lookup.orders else None)
            if not matched:
                return {"ok": False, "error": f"لم يتم العثور على الطلب `{order_id}`."}
            if not matched.verified:
                return {"ok": False, "needs_verification": True, "error": "الطلب مسجل بحساب آخر؛ اطلب إيميل الطلب للتحقق قبل طلب التعويض."}
            if matched.warranty_expired_at_complaint is True:
                return {"ok": False, "warranty_expired": True, "error": f"انتهى ضمان الطلب `{matched.order_id}` ({matched.warranty_details})."}

            existing = db["ai_replacement_tickets"].find_one(
                {"order_id": matched.order_id, "status": {"$in": ["awaiting_supplier", "delivered_to_customer", "refunded_to_customer", "awaiting_owner_supplier"]}}
            )
            if existing:
                return {
                    "ok": True,
                    "already_exists": True,
                    "ticket_id": str(existing["_id"]),
                    "status": existing.get("status"),
                    "message": "تذكرة الاستبدال لهذا الطلب مسجلة مسبقاً وتحت المتابعة.",
                }

            cu = db["ai_customers"].find_one(
                {"user_id": int(customer_user_id)}, {"username": 1, "proof_media_msg_ids": 1}
            ) or db["users"].find_one({"user_id": _uid_query(customer_user_id)}, {"username": 1}) or {}
            cust_uname = str(cu.get("username") or "").lstrip("@")
            proof_ids = [int(x) for x in (cu.get("proof_media_msg_ids") or []) if str(x).isdigit()][-6:]
            ticket_id = f"REP_{int(time.time())}_{matched.order_id[-6:]}"

            sup = self._resolve_order_supplier_sync(db, matched.order_id, customer_user_id)
            if not sup.get("ok") or (not sup.get("supplier_username") and not sup.get("supplier_user_id")):
                pending_ticket = {
                    "_id": ticket_id,
                    "customer_user_id": int(customer_user_id),
                    "customer_username": cust_uname,
                    "customer_lang": customer_lang,
                    "order_id": matched.order_id,
                    "ext_order_id": sup.get("ext_order_id", "") if sup.get("ok") else "",
                    "product_id": sup.get("product_id", "") if sup.get("ok") else "",
                    "product_name": matched.product_name or (sup.get("product_name", "") if sup.get("ok") else ""),
                    "delivered_item": sup.get("delivered_item", "") if sup.get("ok") else "",
                    "issue_summary": issue_summary[:350],
                    "supplier_user_id": 0,
                    "supplier_username": "",
                    "store_source": sup.get("store_name", "LARA STOCK") if sup.get("ok") else "LARA STOCK",
                    "proof_media_msg_ids": proof_ids,
                    "proofs_forwarded_count": 0,
                    "status": "awaiting_owner_supplier",
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                db["ai_replacement_tickets"].insert_one(pending_ticket)
                return {
                    "ok": False,
                    "needs_owner_supplier": True,
                    "needs_escalate": True,
                    "ticket_id": ticket_id,
                    "order_id": matched.order_id,
                    "product_id": pending_ticket["product_id"],
                    "product_name": pending_ticket["product_name"],
                    "customer_user_id": int(customer_user_id),
                    "error": f"لم يُحدد مزوّد للمنتج `{pending_ticket['product_name']}` بعد؛ تم حفظ التذكرة ({ticket_id}) وإرسال سؤال للمالك بالبوت لتحديد المزوّد وحفظه مستقبلاً.",
                }

            ticket = {
                "_id": ticket_id,
                "customer_user_id": int(customer_user_id),
                "customer_username": cust_uname,
                "customer_lang": customer_lang,
                "order_id": matched.order_id,
                "ext_order_id": sup.get("ext_order_id", ""),
                "product_id": sup.get("product_id", ""),
                "product_name": matched.product_name or sup.get("product_name", ""),
                "delivered_item": sup.get("delivered_item", ""),
                "issue_summary": issue_summary[:350],
                "supplier_user_id": int(sup.get("supplier_user_id") or 0),
                "supplier_username": str(sup.get("supplier_username") or "").lower(),
                "store_source": sup.get("store_name", ""),
                "proof_media_msg_ids": proof_ids,
                "proofs_forwarded_count": 0,
                "status": "awaiting_supplier",
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            db["ai_replacement_tickets"].insert_one(ticket)
            ref_str = f" | Store Ref: {sup['ext_order_id']}" if sup.get("ext_order_id") else ""
            supplier_msg = (
                f"Hello, we have an issue with an order from your store ({sup.get('store_name')}).\n"
                f"Order: {matched.order_id}{ref_str}\n"
                f"Product: {ticket['product_name']}\n"
                f"Delivered item/key: {ticket['delivered_item']}\n"
                f"Issue: {issue_summary[:280]}\n"
                "Please check the attached proof/details and provide a replacement key/account or solution as soon as possible. Thank you!"
            )
            return {
                "ok": True,
                "ticket_id": ticket_id,
                "order_id": matched.order_id,
                "product_name": ticket["product_name"],
                "supplier_user_id": ticket["supplier_user_id"],
                "supplier_username": ticket["supplier_username"],
                "proof_media_msg_ids": proof_ids,
                "supplier_message": supplier_msg,
            }
        except Exception as exc:
            return {"ok": False, "error": f"خطأ أثناء إنشاء تذكرة التعويض: {exc}"}

    async def get_open_replacement_tickets_for_supplier(
        self, supplier_user_id: int, supplier_username: str = ""
    ) -> list[dict[str, Any]]:
        if self._mode != "mongodb":
            return []
        return await asyncio.to_thread(
            self._get_open_replacement_tickets_sync, int(supplier_user_id), supplier_username.strip().lstrip("@").lower()
        )

    def _get_open_replacement_tickets_sync(self, supplier_user_id: int, supplier_username: str) -> list[dict[str, Any]]:
        try:
            db = self._get_mongo_db()
            or_q: list[dict[str, Any]] = []
            if supplier_user_id:
                or_q.append({"supplier_user_id": _uid_query(supplier_user_id)})
            if supplier_username:
                or_q.append({"supplier_username": supplier_username.lower()})
            if not or_q:
                return []
            out: list[dict[str, Any]] = []
            for doc in db["ai_replacement_tickets"].find({"$or": or_q, "status": "awaiting_supplier"}).sort("_id", -1).limit(8):
                out.append(
                    {
                        "ticket_id": str(doc["_id"]),
                        "order_id": str(doc.get("order_id") or ""),
                        "product_name": str(doc.get("product_name") or ""),
                        "delivered_item": str(doc.get("delivered_item") or "")[:120],
                        "issue_summary": str(doc.get("issue_summary") or ""),
                        "customer_user_id": doc.get("customer_user_id"),
                        "customer_lang": doc.get("customer_lang", "Arabic"),
                        "created_at": str(doc.get("created_at") or ""),
                    }
                )
            return out
        except Exception:
            return []

    @staticmethod
    def _resolve_order_paid_price_sync(db: Any, order_id: str, ext_order_id: str = "") -> dict[str, float]:
        """Resolve the exact amount paid by the customer (NEVER wholesale supplier cost)."""
        oid = (order_id or "").strip()
        eoid = (ext_order_id or "").strip()
        q_list: list[dict[str, Any]] = []
        if oid:
            q_list.append({"order_id": oid})
            if ObjectId.is_valid(oid):
                q_list.append({"_id": ObjectId(oid)})
        if eoid:
            q_list.append({"ext_order_id": eoid})
        if not q_list:
            return {"paid_usd": 0.0, "cost_usd": 0.0}

        for cname in ("ext_orders", "orders", "shop_orders", "api_orders"):
            od = db[cname].find_one({"$or": q_list})
            if not od:
                continue
            cost_val = 0.0
            for cf in ("cost_total", "cost_price", "base_price"):
                if od.get(cf) is not None:
                    try:
                        cost_val = max(0.0, float(od[cf]))
                        break
                    except (TypeError, ValueError):
                        pass
            for pf in ("price", "sell_price", "total_price", "amount_usd", "total", "paid_amount"):
                if od.get(pf) is not None:
                    try:
                        pv = float(od[pf])
                        if pv > 0:
                            return {"paid_usd": round(pv, 2), "cost_usd": round(cost_val, 4)}
                    except (TypeError, ValueError):
                        pass
            qty = 1
            try:
                qty = max(1, int(od.get("quantity") or 1))
            except (TypeError, ValueError):
                qty = 1
            # Fallback to product catalog sell_price if order doc omitted explicit price
            if od.get("ext_product_id"):
                ep_q: list[dict[str, Any]] = [{"ext_id": str(od["ext_product_id"])}]
                if ObjectId.is_valid(str(od["ext_product_id"])):
                    ep_q.append({"_id": ObjectId(str(od["ext_product_id"]))})
                ep = db["ext_products"].find_one({"$or": ep_q}, {"sell_price": 1}) or {}
                if ep.get("sell_price"):
                    try:
                        return {"paid_usd": round(float(ep["sell_price"]) * qty, 2), "cost_usd": round(cost_val, 4)}
                    except (TypeError, ValueError):
                        pass
            if od.get("product_id"):
                pr = db["products"].find_one({"id": str(od["product_id"])}, {"price": 1, "sell_price": 1}) or {}
                for kf in ("sell_price", "price"):
                    if pr.get(kf):
                        try:
                            return {"paid_usd": round(float(pr[kf]) * qty, 2), "cost_usd": round(cost_val, 4)}
                        except (TypeError, ValueError):
                            pass
        return {"paid_usd": 0.0, "cost_usd": 0.0}

    async def get_supplier_memory_context(self, supplier_user_id: int, supplier_username: str = "") -> dict[str, Any]:
        if self._mode != "mongodb":
            return {}
        return await asyncio.to_thread(
            self._get_supplier_memory_sync, int(supplier_user_id), supplier_username.strip().lstrip("@").lower()
        )

    def _get_supplier_memory_sync(self, supplier_user_id: int, supplier_username: str) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            or_q: list[dict[str, Any]] = [{"user_id": _uid_query(supplier_user_id)}]
            if supplier_username:
                or_q.append({"username": {"$regex": f"^{re.escape(supplier_username)}$", "$options": "i"}})
            ac = db["ai_customers"].find_one({"$or": or_q}, {"owner_notes": 1, "supplier_category": 1, "full_name": 1, "username": 1}) or {}
            cfg = db["ai_support_config"].find_one({"_id": "main"}, {"supplier_directory": 1}) or {}
            dir_entry = None
            for item in cfg.get("supplier_directory") or []:
                if not isinstance(item, dict):
                    continue
                if (supplier_user_id and int(item.get("user_id") or 0) == supplier_user_id) or (
                    supplier_username and str(item.get("username") or "").lstrip("@").lower() == supplier_username
                ):
                    dir_entry = item
                    break
            recent_closed: list[dict[str, Any]] = []
            tk_q: list[dict[str, Any]] = []
            if supplier_user_id:
                tk_q.append({"supplier_user_id": _uid_query(supplier_user_id)})
            if supplier_username:
                tk_q.append({"supplier_username": supplier_username})
            if tk_q:
                for doc in db["ai_replacement_tickets"].find(
                    {"$or": tk_q, "status": {"$in": ["delivered_to_customer", "refunded_to_customer", "escalated"]}}
                ).sort("_id", -1).limit(5):
                    recent_closed.append(
                        {
                            "ticket_id": str(doc.get("_id")),
                            "order_id": str(doc.get("order_id") or ""),
                            "product_name": str(doc.get("product_name") or ""),
                            "status": str(doc.get("status") or ""),
                            "refunded_amount_usd": doc.get("refunded_amount_usd"),
                            "updated_at": str(doc.get("updated_at") or ""),
                        }
                    )
            return {
                "supplier_name": str(ac.get("full_name") or ""),
                "supplier_username": str(ac.get("username") or supplier_username),
                "supplier_category": str((dir_entry or {}).get("note") or ac.get("supplier_category") or ""),
                "owner_notes": list(ac.get("owner_notes") or [])[-8:],
                "recent_handled_tickets": recent_closed,
            }
        except Exception:
            return {}

    async def complete_supplier_replacement(
        self,
        ticket_id: str,
        supplier_user_id: int,
        replacement_payload: str,
        customer_message: str = "",
        resolution_type: str = "replacement",
    ) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {"ok": False, "error": "قاعدة البيانات غير متصلة."}
        return await asyncio.to_thread(
            self._complete_supplier_replacement_sync,
            ticket_id.strip(),
            int(supplier_user_id),
            replacement_payload.strip(),
            customer_message.strip(),
            (resolution_type or "replacement").strip().lower(),
        )

    def _complete_supplier_replacement_sync(
        self,
        ticket_id: str,
        supplier_user_id: int,
        replacement_payload: str,
        customer_message: str,
        resolution_type: str = "replacement",
    ) -> dict[str, Any]:
        try:
            db = self._get_mongo_db()
            if not replacement_payload:
                return {"ok": False, "error": "نص التعويض فارغ."}
            t_peek = db["ai_replacement_tickets"].find_one({"_id": ticket_id, "status": "awaiting_supplier"})
            if not t_peek:
                return {"ok": False, "error": f"التذكرة `{ticket_id}` غير موجودة أو تم تسليمها مسبقاً."}

            low_pay = replacement_payload.lower()
            looks_like_item = bool(
                re.search(r"https?://|\||[a-z0-9._%+-]+@[a-z0-9.-]+|\bsk-[a-z0-9]{10,}", low_pay)
            )
            is_refund = resolution_type == "refund" or (
                not looks_like_item
                and bool(re.search(r"\brefund(?:ed)?\b|مسترد|استرجاع|استرداد|تم\s*استرداد", low_pay))
            )
            now_iso = datetime.now(timezone.utc).isoformat()
            c_uid = int(t_peek["customer_user_id"])
            order_id = str(t_peek.get("order_id") or "")

            if is_refund:
                price_info = self._resolve_order_paid_price_sync(db, order_id, str(t_peek.get("ext_order_id") or ""))
                paid_usd = round(float(price_info.get("paid_usd") or 0.0), 2)
                if paid_usd <= 0:
                    return {
                        "ok": False,
                        "needs_escalate": True,
                        "error": f"تعذر تحديد سعر الشراء المدفوع من العميل للطلب `{order_id}` للاسترداد التلقائي؛ لا تستخدم سعر المزود وحوّل الحالة للأدمن.",
                    }
                u_doc = db["users"].find_one({"user_id": _uid_query(c_uid)}, {"user_id": 1, "balance": 1})
                if not u_doc:
                    return {
                        "ok": False,
                        "needs_escalate": True,
                        "error": f"تعذر العثور على حساب العميل `{c_uid}` في البوت لإضافة مبلغ الاسترداد (${paid_usd:.2f}).",
                    }
                existing_log = db["balance_logs"].find_one(
                    {
                        "user_id": _uid_query(c_uid),
                        "type": {"$in": ["compensation", "deposit"]},
                        "note": {"$regex": re.escape(order_id), "$options": "i"},
                    }
                )
                if existing_log:
                    return {
                        "ok": False,
                        "already_refunded": True,
                        "error": f"تم تعويض هذا الطلب `{order_id}` مسبقاً في سجل الرصيد.",
                    }
                t_before = db["ai_replacement_tickets"].find_one_and_update(
                    {"_id": ticket_id, "status": "awaiting_supplier"},
                    {
                        "$set": {
                            "status": "refunded_to_customer",
                            "resolution_type": "refund",
                            "refunded_amount_usd": paid_usd,
                            "supplier_cost_note": replacement_payload[:250],
                            "supplier_reply": replacement_payload[:1000],
                            "supplier_user_id_actual": int(supplier_user_id),
                            "refund_credited_at": now_iso,
                            "updated_at": now_iso,
                        }
                    },
                    return_document=ReturnDocument.AFTER,
                )
                if not t_before:
                    return {"ok": False, "error": f"التذكرة `{ticket_id}` تمت معالجتها مسبقاً."}
                u_after = db["users"].find_one_and_update(
                    {"user_id": _uid_query(c_uid)},
                    {"$inc": {"balance": paid_usd}},
                    return_document=ReturnDocument.AFTER,
                ) or {}
                new_bal = round(float(u_after.get("balance") or paid_usd), 2)
                db["balance_logs"].insert_one(
                    {
                        "user_id": int(c_uid),
                        "type": "compensation",
                        "amount": paid_usd,
                        "old_balance": round(new_bal - paid_usd, 2),
                        "new_balance": new_bal,
                        "balance_source": "ai_support_supplier_refund",
                        "note": f"Auto-refund for {order_id} (Ticket {ticket_id})",
                        "by_admin": "AI_SUPPORT_REFUND",
                        "date": datetime.now(timezone.utc),
                    }
                )
                return {
                    "ok": True,
                    "resolution_type": "refund",
                    "refund_credited": True,
                    "needs_bot_notify": True,
                    "ticket_id": ticket_id,
                    "order_id": order_id,
                    "product_name": str(t_before.get("product_name") or ""),
                    "customer_user_id": c_uid,
                    "customer_username": str(t_before.get("customer_username") or ""),
                    "customer_lang": str(t_before.get("customer_lang") or "Arabic"),
                    "refund_amount_usd": paid_usd,
                    "new_balance": new_bal,
                    "customer_message": customer_message,
                }

            t_before = db["ai_replacement_tickets"].find_one_and_update(
                {"_id": ticket_id, "status": "awaiting_supplier"},
                {
                    "$set": {
                        "status": "delivered_to_customer",
                        "resolution_type": "replacement",
                        "replacement_payload": replacement_payload[:1000],
                        "supplier_reply": replacement_payload[:1000],
                        "supplier_user_id_actual": int(supplier_user_id),
                        "updated_at": now_iso,
                    }
                },
                return_document=ReturnDocument.AFTER,
            )
            if not t_before:
                return {"ok": False, "error": f"التذكرة `{ticket_id}` غير موجودة أو تم تسليمها مسبقاً."}
            return {
                "ok": True,
                "resolution_type": "replacement",
                "ticket_id": ticket_id,
                "order_id": order_id,
                "product_name": str(t_before.get("product_name") or ""),
                "customer_user_id": int(t_before["customer_user_id"]),
                "customer_username": str(t_before.get("customer_username") or ""),
                "customer_lang": str(t_before.get("customer_lang") or "Arabic"),
                "replacement_payload": replacement_payload,
                "customer_message": customer_message,
            }
        except Exception as exc:
            return {"ok": False, "error": f"تعذر إغلاق التذكرة: {exc}"}

    async def escalate_supplier_ticket(self, ticket_id: str, reason: str) -> dict[str, Any]:
        if self._mode != "mongodb":
            return {"ok": False}
        def _run() -> dict[str, Any]:
            db = self._get_mongo_db()
            res = db["ai_replacement_tickets"].find_one_and_update(
                {"_id": ticket_id.strip(), "status": "awaiting_supplier"},
                {"$set": {"status": "escalated", "escalation_reason": reason[:300], "updated_at": datetime.now(timezone.utc).isoformat()}},
                return_document=ReturnDocument.AFTER,
            )
            return {"ok": bool(res), "ticket": res or {}}
        return await asyncio.to_thread(_run)

    async def record_ticket_proofs_forwarded(self, ticket_id: str, count: int) -> None:
        if self._mode != "mongodb" or not ticket_id:
            return
        def _run() -> None:
            try:
                db = self._get_mongo_db()
                db["ai_replacement_tickets"].update_one(
                    {"_id": ticket_id.strip()},
                    {"$set": {"proofs_forwarded_count": int(max(0, count)), "updated_at": datetime.now(timezone.utc).isoformat()}},
                )
            except Exception:
                pass
        await asyncio.to_thread(_run)

    async def _lookup_http_api(self, query: str) -> StoreLookupResult:
        if not self._api_url:
            return StoreLookupResult(
                configured=False,
                found=False,
                orders=[],
                error="STORE_API_URL is not set",
            )
        headers = {"Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            resp = await self._http.get(
                f"{self._api_url}/orders/lookup",
                params={"q": query},
                headers=headers,
            )
            resp.raise_for_status()
            payload = resp.json()
            raw_orders = payload.get("orders", []) if isinstance(payload, dict) else []
            orders = [
                OrderRecord(
                    order_id=str(item.get("order_id", "")),
                    customer_id=str(item.get("customer_id", "")),
                    product_name=str(item.get("product_name", "")),
                    purchased_at=str(item.get("purchased_at", "")),
                    has_warranty=item.get("has_warranty"),
                    warranty_minutes=item.get("warranty_minutes"),
                    warranty_expires_at=str(item.get("warranty_expires_at", "")),
                    warranty_expired_at_complaint=item.get("warranty_expired_at_complaint"),
                    warranty_details=str(item.get("warranty_details", "")),
                    status=str(item.get("status", "")),
                )
                for item in raw_orders
                if isinstance(item, dict)
            ]
            return StoreLookupResult(
                configured=True,
                found=len(orders) > 0,
                orders=orders,
            )
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            return StoreLookupResult(
                configured=True,
                found=False,
                orders=[],
                error=f"Store API lookup failed: {exc}",
            )
