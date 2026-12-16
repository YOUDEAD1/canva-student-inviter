from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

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
    warranty_details: str
    status: str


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
            return {
                "configured": True,
                "found": False,
                "error": self.error,
            }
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
                    "warranty_details": o.warranty_details,
                    "status": o.status,
                }
                for o in self.orders
            ],
        }


def _infer_warranty(desc: str) -> tuple[Optional[bool], str]:
    cleaned = desc.strip()
    if not cleaned:
        return None, "غير محدد في وصف المنتج"
    lowered = cleaned.lower()
    if "بدون ضمان" in cleaned or "no warranty" in lowered or "without warranty" in lowered:
        return False, cleaned[:300]
    if "ضمان" in cleaned or "warranty" in lowered or "guarantee" in lowered:
        return True, cleaned[:300]
    return None, cleaned[:300]


def _format_ts(value: Any, fallback_oid: Any = None) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(fallback_oid, ObjectId):
        return fallback_oid.generation_time.isoformat()
    return "غير متوفر"


class StoreAdapter:
    """Adapter for querying external store orders, purchase dates, and warranty status."""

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

    async def lookup_orders(self, query: str) -> StoreLookupResult:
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
            return await asyncio.to_thread(self._lookup_mongodb_sync, cleaned)

        if self._mode == "http_api":
            return await self._lookup_http_api(cleaned)

        return StoreLookupResult(
            configured=False,
            found=False,
            orders=[],
            error=f"Unsupported STORE_DB_MODE: {self._mode}",
        )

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

            for doc in db["used_transactions"].find(
                {"$or": [{"transaction_id": tx_query}, {"display_transaction_id": tx_query}]}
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

            for doc in db["onchain_claims"].find({"tx": tx_query}).limit(5):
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
                {"$or": [{"tx": tx_query}, {"tx_raw": tx_query}, {"pending_id": tx_query}]}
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

            for doc in db["wrong_amount_deposits"].find({"tx_id": tx_query}).limit(5):
                _record(
                    "wrong_amount_deposits",
                    str(doc.get("tx_id") or tx_query),
                    doc.get("user_id"),
                    f"received={doc.get('received_amount','')} / expected={doc.get('expected_amount','')}",
                    doc.get("coin"),
                    str(doc.get("status") or "wrong_amount"),
                    _format_ts(doc.get("timestamp"), doc.get("_id")),
                )

            for doc in db["pending_deposits"].find({"pending_id": tx_query}).limit(3):
                _record(
                    "pending_deposits",
                    str(doc.get("pending_id") or tx_query),
                    doc.get("user_id"),
                    doc.get("unique_amount_usd") or doc.get("base_amount_usd"),
                    doc.get("coin"),
                    str(doc.get("status") or "pending"),
                    _format_ts(doc.get("created_at"), doc.get("_id")),
                )

            return {
                "configured": True,
                "found": len(matches) > 0,
                "claiming_user_id": claiming_user_id,
                "impersonation_alert": impersonation_alert,
                "matches": matches,
            }
        except Exception as exc:
            return {
                "configured": True,
                "found": False,
                "error": f"TXID lookup failed: {exc}",
            }

    def _lookup_mongodb_sync(self, query: str) -> StoreLookupResult:
        try:
            db = self._get_mongo_db()
            user_id: Optional[int] = None

            if query.lstrip("-").isdigit():
                user_id = int(query)
            elif query.startswith("@") or not query.upper().startswith("ORD"):
                uname = query.lstrip("@")
                user_doc = db["users"].find_one(
                    {"username": {"$regex": f"^{uname}$", "$options": "i"}},
                    {"user_id": 1},
                )
                if user_doc and user_doc.get("user_id") is not None:
                    user_id = int(user_doc["user_id"])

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
                desc = str(prod.get("desc_ar") or prod.get("desc_en") or "")
                has_w, w_details = _infer_warranty(desc)
                records.append(
                    OrderRecord(
                        order_id=str(doc.get("order_id") or doc.get("_id")),
                        customer_id=str(doc.get("user_id") or ""),
                        product_name=str(
                            doc.get("product_name")
                            or prod.get("name_ar")
                            or prod.get("name_en")
                            or doc.get("product_id")
                            or ""
                        ),
                        purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                        has_warranty=has_w,
                        warranty_details=w_details,
                        status=str(doc.get("status") or doc.get("delivery_status") or "unknown"),
                    )
                )

            if len(records) < 5:
                for doc in db["orders"].find({"$or": or_filters}).sort("_id", -1).limit(5 - len(records)):
                    prod = get_product(doc.get("product_id"))
                    desc = str(prod.get("desc_ar") or prod.get("desc_en") or "")
                    has_w, w_details = _infer_warranty(desc)
                    records.append(
                        OrderRecord(
                            order_id=str(doc.get("order_id") or doc.get("_id")),
                            customer_id=str(doc.get("user_id") or ""),
                            product_name=str(
                                prod.get("name_ar")
                                or prod.get("name_en")
                                or doc.get("product_id")
                                or ""
                            ),
                            purchased_at=_format_ts(doc.get("created_at"), doc.get("_id")),
                            has_warranty=has_w,
                            warranty_details=w_details,
                            status="delivered" if doc.get("code_delivered") else "recorded",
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
