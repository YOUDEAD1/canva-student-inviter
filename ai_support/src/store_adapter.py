from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from bson import ObjectId
from pymongo import MongoClient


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
            tx_variants = list(
                dict.fromkeys([tx_query, tx_no_0x, tx_with_0x, tx_no_0x.lower(), tx_with_0x.lower()])
            )
            tx_in = {"$in": tx_variants}

            for doc in db["used_transactions"].find(
                {"$or": [{"transaction_id": tx_in}, {"display_transaction_id": tx_in}]}
            ).limit(5):
                _record(
                    "used_transactions",
                    str(doc.get("display_transaction_id") or doc.get("transaction_id") or tx_query),
                    doc.get("user_id"),
                    doc.get("amount"),
                    doc.get("method"),
                    "credited/used",
                    _format_ts(doc.get("created_at"), doc.get("_id")),
                )

            for doc in db["onchain_claims"].find({"tx": tx_in}).limit(5):
                _record(
                    "onchain_claims",
                    str(doc.get("tx") or tx_query),
                    doc.get("user_id"),
                    doc.get("amount"),
                    f"{doc.get('chain', '')} {doc.get('token', '')}".strip(),
                    "completed" if doc.get("done") else "pending_claim",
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

            for doc in db["pending_deposits"].find({"pending_id": tx_in}).limit(3):
                _record(
                    "pending_deposits",
                    str(doc.get("pending_id") or tx_query),
                    doc.get("user_id"),
                    doc.get("unique_amount_usd") or doc.get("base_amount_usd"),
                    doc.get("coin"),
                    str(doc.get("status") or "pending"),
                    _format_ts(doc.get("created_at"), doc.get("_id")),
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

            onchain_check: dict[str, Any] = {}
            invalid_or_not_found = False
            if tx_query.lower().startswith("0x"):
                if len(tx_query) != 66:
                    invalid_or_not_found = True
                    onchain_check = {"chain": "EVM", "confirmed": False, "note": "طول الـ TXID غير صحيح"}
                else:
                    try:
                        with httpx.Client(timeout=6.0) as rpc:
                            r = rpc.post(
                                "https://bsc-dataseed.binance.org/",
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "eth_getTransactionReceipt",
                                    "params": [tx_with_0x.lower()],
                                },
                            )
                            data = r.json().get("result")
                            if data:
                                transfer_sig = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
                                actual_recipient = ""
                                token_contract = str(data.get("to") or "")
                                for lg in data.get("logs") or []:
                                    topics = lg.get("topics") or []
                                    if len(topics) >= 3 and str(topics[0]).lower() == transfer_sig:
                                        actual_recipient = "0x" + str(topics[2])[-40:]
                                        token_contract = str(lg.get("address") or token_contract)
                                        break
                                onchain_check = {
                                    "chain": "BSC",
                                    "confirmed": data.get("status") == "0x1",
                                    "block_number": int(data.get("blockNumber", "0x0"), 16),
                                    "actual_recipient_wallet": actual_recipient or token_contract,
                                    "token_contract": token_contract,
                                }
                            else:
                                invalid_or_not_found = True
                                onchain_check = {"chain": "BSC", "confirmed": False, "note": "not found on BSC"}
                    except Exception as exc:
                        onchain_check = {"chain": "BSC", "error": str(exc)}
            elif re.fullmatch(r"[0-9a-fA-F]{64}", tx_no_0x):
                try:
                    with httpx.Client(timeout=6.0) as rpc:
                        tron_resp = rpc.post(
                            "https://api.trongrid.io/wallet/gettransactioninfobyid",
                            json={"value": tx_no_0x},
                        )
                        tron_data = tron_resp.json() if tron_resp.status_code == 200 else {}
                        if isinstance(tron_data, dict) and tron_data.get("id"):
                            receipt_res = str((tron_data.get("receipt") or {}).get("result") or "SUCCESS")
                            onchain_check = {
                                "chain": "TRON",
                                "confirmed": receipt_res == "SUCCESS",
                                "block_number": tron_data.get("blockNumber"),
                                "receipt_result": receipt_res,
                            }
                        else:
                            ltc_resp = rpc.get(
                                f"https://api.blockcypher.com/v1/ltc/main/txs/{tx_no_0x}"
                            )
                            if ltc_resp.status_code == 200:
                                ltc_data = ltc_resp.json()
                                if isinstance(ltc_data, dict) and ltc_data.get("hash"):
                                    confs = int(ltc_data.get("confirmations") or 0)
                                    onchain_check = {
                                        "chain": "LTC",
                                        "confirmed": confs > 0,
                                        "confirmations": confs,
                                        "block_height": ltc_data.get("block_height"),
                                        "total_satoshis": ltc_data.get("total"),
                                    }
                            if not onchain_check:
                                invalid_or_not_found = True
                                onchain_check = {
                                    "chain": "TRON/LTC",
                                    "confirmed": False,
                                    "note": "not found on TRON or LTC",
                                }
                except Exception as exc:
                    onchain_check = {"chain": "TRON/LTC", "error": str(exc)}

            # Reserve/lock valid unclaimed TXID in ai_tx_claims to prevent double-claims/fraud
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

            return {
                "configured": True,
                "found": len(matches) > 0,
                "claiming_user_id": claiming_user_id,
                "impersonation_alert": impersonation_alert,
                "invalid_or_not_found_txid": invalid_or_not_found,
                "matches": matches,
                "onchain_check": onchain_check,
                "reserved_in_db": not matches and claiming_user_id is not None and not invalid_or_not_found,
            }
        except Exception as exc:
            return {
                "configured": True,
                "found": False,
                "error": f"TXID lookup failed: {exc}",
            }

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
