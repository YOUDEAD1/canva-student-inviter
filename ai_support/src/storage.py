from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken
from pymongo import MongoClient


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str
    created_at: str


@dataclass(frozen=True)
class CustomerState:
    user_id: int
    username: str
    full_name: str
    paused: bool
    escalated: bool
    last_seen: str


class SupportStorage:
    """SQLite persistence for support sessions, customer state, learned style, and message history."""

    def __init__(
        self,
        db_path: Path,
        encryption_key: str = "",
        mongo_uri: str = "",
        mongo_db_name: str = "shop_db",
        mongo_db: Any = None,
    ) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fernet: Optional[Fernet] = (
            Fernet(encryption_key.encode("utf-8")) if encryption_key else None
        )
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._mongo_client: Optional[MongoClient] = (
            MongoClient(mongo_uri, serverSelectionTimeoutMS=6000)
            if (mongo_db is None and mongo_uri.strip())
            else None
        )
        self._mongo_db = (
            mongo_db
            if mongo_db is not None
            else (
                self._mongo_client[mongo_db_name.strip() or "shop_db"]
                if self._mongo_client is not None
                else None
            )
        )
        self._restore_from_mongo_if_empty()
        self._restore_tracking_ids_from_mongo()

    def _restore_tracking_ids_from_mongo(self) -> None:
        """Merge ai_sent_msg_ids, human_sent_msg_ids, and ai_tracked_min from MongoDB so restarts never lose owner tracking."""
        if self._mongo_db is None:
            return
        try:
            cfg = self._mongo_db["ai_support_config"].find_one(
                {"_id": "main"},
                {"ai_sent_msg_ids": 1, "human_sent_msg_ids": 1, "ai_tracked_min": 1},
            ) or {}
            for key in ("ai_sent_msg_ids", "human_sent_msg_ids"):
                remote = cfg.get(key)
                if isinstance(remote, list) and remote:
                    local = self._get_kv_json(key, [])
                    merged: list[str] = [str(x) for x in local] if isinstance(local, list) else []
                    seen = set(merged)
                    for item in remote:
                        s = str(item)
                        if s and s not in seen:
                            seen.add(s)
                            merged.append(s)
                    merged = merged[-800:]
                    with self._conn:
                        self._conn.execute(
                            "INSERT INTO kv_store (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, json.dumps(merged, ensure_ascii=False)),
                        )
            remote_min = cfg.get("ai_tracked_min")
            if isinstance(remote_min, dict) and remote_min:
                local_min = self._get_kv_json("ai_tracked_min", {})
                merged_min = dict(local_min) if isinstance(local_min, dict) else {}
                for k, v in remote_min.items():
                    if k not in merged_min and str(v).lstrip("-").isdigit():
                        merged_min[str(k)] = int(v)
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO kv_store (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        ("ai_tracked_min", json.dumps(merged_min, ensure_ascii=False)),
                    )
        except Exception:
            pass

    def _restore_from_mongo_if_empty(self) -> None:
        if self._mongo_db is None:
            return
        try:
            count = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            if count == 0:
                for c in self._mongo_db["ai_customers"].find({}).limit(500):
                    with self._conn:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO customers (user_id, username, full_name, paused, escalated, last_seen)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                int(c["user_id"]),
                                str(c.get("username") or ""),
                                str(c.get("full_name") or ""),
                                1 if c.get("paused") else 0,
                                1 if c.get("escalated") else 0,
                                str(c.get("last_seen") or self._now_iso()),
                            ),
                        )
                for m in self._mongo_db["ai_messages"].find({}).sort("_id", -1).limit(2000):
                    with self._conn:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO messages (user_id, tg_msg_id, role, content, created_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                int(m["user_id"]),
                                m.get("tg_msg_id"),
                                str(m.get("role") or "user"),
                                str(m.get("content") or ""),
                                str(m.get("created_at") or self._now_iso()),
                            ),
                        )
            cfg = self._mongo_db["ai_support_config"].find_one(
                {"_id": "main"},
                {
                    "learned_style": 1,
                    "learned_examples": 1,
                    "admin_ai_rules": 1,
                    "evolved_knowledge": 1,
                    "confidential_terms": 1,
                    "supplier_user_ids": 1,
                    "support_gemini_model": 1,
                    "ai_sent_msg_ids": 1,
                    "human_sent_msg_ids": 1,
                    "ai_tracked_min": 1,
                },
            )
            if cfg:
                if cfg.get("learned_style") and not self.get_learned_style():
                    self.set_learned_style(str(cfg["learned_style"]))
                for kv_key in (
                    "ai_sent_msg_ids",
                    "human_sent_msg_ids",
                    "ai_tracked_min",
                    "learned_examples",
                    "admin_ai_rules",
                    "evolved_knowledge",
                    "confidential_terms",
                    "supplier_user_ids",
                    "support_gemini_model",
                ):
                    val = cfg.get(kv_key)
                    if val and not self._conn.execute("SELECT 1 FROM kv_store WHERE key = ?", (kv_key,)).fetchone():
                        raw_val = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
                        with self._conn:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO kv_store (key, value) VALUES (?, ?)",
                                (kv_key, raw_val),
                            )
        except Exception:
            pass

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS customers (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    paused INTEGER NOT NULL DEFAULT 0,
                    escalated INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    tg_msg_id INTEGER,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_user_id_id
                    ON messages (user_id, id DESC);

                CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_user_tg_msg
                    ON messages (user_id, tg_msg_id)
                    WHERE tg_msg_id IS NOT NULL;
                """
            )

    def close(self) -> None:
        self._conn.close()
        if self._mongo_client is not None:
            self._mongo_client.close()
            self._mongo_client = None

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _encrypt(self, plaintext: str) -> str:
        if not self._fernet:
            return plaintext
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def _decrypt(self, stored: str) -> str:
        if not self._fernet:
            return stored
        try:
            return self._fernet.decrypt(stored.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError(
                "Stored session cannot be decrypted with current SESSION_ENCRYPTION_KEY"
            ) from exc

    def save_support_session(self, session_string: str) -> None:
        encoded = self._encrypt(session_string.strip())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('support_session', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (encoded,),
            )

    def get_support_session(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'support_session'"
        ).fetchone()
        if not row:
            return ""
        return self._decrypt(row["value"])

    def clear_support_session(self) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM kv_store WHERE key = 'support_session'")

    def save_ai_api_keys(self, keys: list[str]) -> None:
        cleaned = [k.strip() for k in keys if k.strip()]
        encoded = self._encrypt(",".join(cleaned))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('ai_api_keys', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (encoded,),
            )

    def get_ai_api_keys(self) -> list[str]:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'ai_api_keys'"
        ).fetchone()
        if not row or not row["value"]:
            return []
        decrypted = self._decrypt(row["value"])
        return [k.strip() for k in decrypted.split(",") if k.strip()]

    def set_learned_style(self, summary: str) -> None:
        cleaned = summary.strip()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('learned_style', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (cleaned,),
            )
        if self._mongo_db is not None and cleaned:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"learned_style": cleaned}}, upsert=True
                )
            except Exception:
                pass

    def record_learning_example(self, user_msg: str, admin_reply: str) -> int:
        """Store a recent (customer_msg, human_owner_reply) pair for continuous learning."""
        u = " ".join((user_msg or "").split())[:350]
        a = " ".join((admin_reply or "").split())[:500]
        if not u or len(a) < 8:
            return 0
        examples = self.get_learning_examples()
        if examples and examples[-1] == (u, a):
            return len(examples)
        examples.append((u, a))
        examples = examples[-25:]
        payload = json.dumps(examples, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('learned_examples', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (payload,),
            )
        if self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"learned_examples": examples}}, upsert=True
                )
            except Exception:
                pass
        return len(examples)

    def get_learning_examples(self) -> list[tuple[str, str]]:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'learned_examples'"
        ).fetchone()
        if not row or not row["value"]:
            return []
        try:
            raw = json.loads(row["value"])
            return [(str(x[0]), str(x[1])) for x in raw if isinstance(x, (list, tuple)) and len(x) >= 2]
        except Exception:
            return []

    def get_learned_style(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'learned_style'"
        ).fetchone()
        return row["value"] if row else ""

    def set_admin_ai_rules(self, rules: list[str], sync_mongo: bool = False) -> None:
        cleaned = [str(r).strip() for r in (rules or []) if str(r).strip()]
        payload = json.dumps(cleaned, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('admin_ai_rules', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (payload,),
            )
        if sync_mongo and self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"admin_ai_rules": cleaned}}, upsert=True
                )
            except Exception:
                pass

    def add_admin_ai_rule(self, rule: str) -> bool:
        cleaned = " ".join((rule or "").split())
        if len(cleaned) < 6:
            return False
        cur = self.get_admin_ai_rules()
        if any(cleaned.lower() == r.lower() for r in cur):
            return False
        cur.append(cleaned)
        self.set_admin_ai_rules(cur[-35:], sync_mongo=True)
        return True

    def get_admin_ai_rules(self) -> list[str]:
        raw = self._get_kv_json("admin_ai_rules", [])
        rules = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
        if not rules and self._mongo_db is not None:
            try:
                cfg = self._mongo_db["ai_support_config"].find_one({"_id": "main"}, {"admin_ai_rules": 1}) or {}
                rules = [str(x).strip() for x in (cfg.get("admin_ai_rules") or []) if str(x).strip()]
                if rules:
                    self.set_admin_ai_rules(rules)
            except Exception:
                pass
        return rules

    def set_confidential_terms(self, terms: list[str], sync_mongo: bool = True) -> None:
        cleaned = list(dict.fromkeys(str(t).strip() for t in (terms or []) if str(t).strip()))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('confidential_terms', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(cleaned, ensure_ascii=False),),
            )
        if sync_mongo and self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"confidential_terms": cleaned}}, upsert=True
                )
            except Exception:
                pass

    def get_confidential_terms(self) -> list[str]:
        raw = self._get_kv_json("confidential_terms", [])
        items = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
        if not items and self._mongo_db is not None:
            try:
                cfg = self._mongo_db["ai_support_config"].find_one({"_id": "main"}, {"confidential_terms": 1}) or {}
                items = [str(x).strip() for x in (cfg.get("confidential_terms") or []) if str(x).strip()]
                if items:
                    self.set_confidential_terms(items, sync_mongo=False)
            except Exception:
                pass
        return items

    def set_supplier_user_ids(self, ids: list[int], sync_mongo: bool = True) -> None:
        cleaned = sorted({int(x) for x in (ids or []) if x})
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('supplier_user_ids', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(cleaned),),
            )
        if sync_mongo and self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"supplier_user_ids": cleaned}}, upsert=True
                )
            except Exception:
                pass

    def get_supplier_user_ids(self) -> list[int]:
        raw = self._get_kv_json("supplier_user_ids", [])
        ids = [int(x) for x in raw if str(x).lstrip("-").isdigit()] if isinstance(raw, list) else []
        if not ids and self._mongo_db is not None:
            try:
                cfg = self._mongo_db["ai_support_config"].find_one({"_id": "main"}, {"supplier_user_ids": 1}) or {}
                ids = sorted({int(x) for x in (cfg.get("supplier_user_ids") or []) if str(x).lstrip("-").isdigit()})
                if ids:
                    self.set_supplier_user_ids(ids, sync_mongo=False)
            except Exception:
                pass
        return ids

    def append_contact_owner_note(
        self,
        user_id: int,
        note: str,
        is_supplier: Optional[bool] = None,
    ) -> list[str]:
        """Persist human-owner notes/instructions tied to a specific customer or supplier chat."""
        uid = int(user_id)
        cleaned = " ".join((note or "").split())[:260]
        if len(cleaned) < 5:
            return self.get_contact_owner_notes(uid)
        key = f"owner_notes_{uid}"
        cur = self._get_kv_json(key, [])
        notes = [str(x) for x in cur if str(x).strip()] if isinstance(cur, list) else []
        ts_lbl = self._now_iso()[:16].replace("T", " ")
        entry = f"[{ts_lbl}] {cleaned}"
        if not notes or notes[-1].split("] ", 1)[-1].lower() != cleaned.lower():
            notes.append(entry)
        notes = notes[-12:]
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, json.dumps(notes, ensure_ascii=False)),
            )
        if self._mongo_db is not None:
            try:
                upd: dict[str, object] = {"owner_notes": notes, "updated_at": self._now_iso()}
                if is_supplier is not None:
                    upd["is_supplier"] = bool(is_supplier)
                self._mongo_db["ai_customers"].update_one({"user_id": uid}, {"$set": upd}, upsert=True)
            except Exception:
                pass
        return notes

    def get_contact_owner_notes(self, user_id: int) -> list[str]:
        uid = int(user_id)
        raw = self._get_kv_json(f"owner_notes_{uid}", [])
        notes = [str(x) for x in raw if str(x).strip()] if isinstance(raw, list) else []
        if not notes and self._mongo_db is not None:
            try:
                doc = self._mongo_db["ai_customers"].find_one({"user_id": uid}, {"owner_notes": 1}) or {}
                notes = [str(x) for x in (doc.get("owner_notes") or []) if str(x).strip()][-12:]
                if notes:
                    with self._conn:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO kv_store (key, value) VALUES (?, ?)",
                            (f"owner_notes_{uid}", json.dumps(notes, ensure_ascii=False)),
                        )
            except Exception:
                pass
        return notes

    def register_known_supplier(
        self,
        user_id: int = 0,
        username: str = "",
        category: str = "",
        products: Optional[list[str]] = None,
    ) -> list[str]:
        """Register supplier metadata, product family mappings, and auto-dispatch any waiting tickets."""
        from .store_adapter import _PRODUCT_FAMILIES, _extract_product_families, _split_pos_neg_families

        uname = str(username or "").strip().lstrip("@")
        if user_id:
            sids = self.get_supplier_user_ids()
            if int(user_id) not in sids:
                sids.append(int(user_id))
                self.set_supplier_user_ids(sids, sync_mongo=True)
        if uname:
            terms = self.get_confidential_terms()
            if uname.lower() not in {t.lower() for t in terms}:
                terms.append(uname)
                self.set_confidential_terms(terms, sync_mongo=True)

        pos_fams, neg_fams = _split_pos_neg_families(f"{' '.join(products or [])} . {category}")
        for raw_p in (products or []):
            tok = str(raw_p).strip().lower()
            if tok and tok not in pos_fams:
                pos_fams.append(tok)

        dispatched_tickets: list[str] = []
        if self._mongo_db is not None and (user_id or uname):
            try:
                now_iso = self._now_iso()
                if not user_id and uname:
                    rx_u = {"$regex": f"^{__import__('re').escape(uname)}$", "$options": "i"}
                    found_u = self._mongo_db["ai_customers"].find_one({"username": rx_u}, {"user_id": 1}) or self._mongo_db["users"].find_one({"username": rx_u}, {"user_id": 1})
                    if found_u and found_u.get("user_id"):
                        user_id = int(found_u["user_id"])
                        sids = self.get_supplier_user_ids()
                        if user_id not in sids:
                            sids.append(user_id)
                            self.set_supplier_user_ids(sids, sync_mongo=True)

                if user_id:
                    upd: dict[str, object] = {"is_supplier": True, "updated_at": now_iso}
                    if category:
                        upd["supplier_category"] = category[:180]
                    if uname:
                        upd["username"] = uname
                    if pos_fams:
                        upd["supplier_products"] = pos_fams
                    self._mongo_db["ai_customers"].update_one({"user_id": int(user_id)}, {"$set": upd}, upsert=True)

                cfg = self._mongo_db["ai_support_config"].find_one({"_id": "main"}, {"supplier_directory": 1}) or {}
                directory = [dict(x) for x in (cfg.get("supplier_directory") or []) if isinstance(x, dict)]
                matched = False
                for item in directory:
                    if (user_id and int(item.get("user_id") or 0) == int(user_id)) or (
                        uname and str(item.get("username") or "").lstrip("@").lower() == uname.lower()
                    ):
                        if user_id:
                            item["user_id"] = int(user_id)
                        if uname:
                            item["username"] = uname
                        if category:
                            item["note"] = category[:180]
                        existing_prods = [str(x).lower() for x in (item.get("products") or []) if str(x).strip()]
                        for f in pos_fams:
                            if f not in existing_prods:
                                existing_prods.append(f)
                        if existing_prods:
                            item["products"] = existing_prods
                        existing_excl = [str(x).lower() for x in (item.get("excluded_products") or []) if str(x).strip()]
                        for f in neg_fams:
                            if f not in existing_excl:
                                existing_excl.append(f)
                        if existing_excl:
                            item["excluded_products"] = existing_excl
                        matched = True
                        break
                if not matched:
                    directory.append(
                        {
                            "user_id": int(user_id or 0),
                            "username": uname,
                            "note": category[:180],
                            "products": pos_fams,
                            "excluded_products": neg_fams,
                        }
                    )
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"supplier_directory": directory[-50:]}}, upsert=True
                )

                # Pin supplier_username directly onto matching MongoDB products docs + queue awaiting tickets
                if pos_fams and uname:
                    import re as _re
                    fam_kws = {f for f in pos_fams}
                    for fam_key, kws in _PRODUCT_FAMILIES:
                        if fam_key in fam_kws:
                            fam_kws.update(kws)
                    rx_p = "|".join(_re.escape(f) for f in fam_kws if len(f) >= 2)
                    if rx_p:
                        p_rx = {"$regex": rx_p, "$options": "i"}
                        self._mongo_db["products"].update_many(
                            {"$or": [{"name_en": p_rx}, {"name_ar": p_rx}]},
                            {"$set": {"supplier_username": uname, "supplier_user_id": int(user_id or 0)}},
                        )
                    pos_set = set(pos_fams)
                    for tk in list(self._mongo_db["ai_replacement_tickets"].find({"status": "awaiting_owner_supplier"})):
                        tk_pname = str(tk.get("product_name") or "")
                        tk_fams = set(_extract_product_families(tk_pname))
                        if (tk_fams & pos_set) or any(f in tk_pname.lower() for f in pos_fams):
                                upd_tk = self._mongo_db["ai_replacement_tickets"].find_one_and_update(
                                    {"_id": tk["_id"], "status": "awaiting_owner_supplier"},
                                    {"$set": {"status": "awaiting_supplier", "supplier_username": uname.lower(), "supplier_user_id": int(user_id or 0), "updated_at": now_iso}},
                                )
                                if upd_tk:
                                    sup_msg = (
                                        f"Hello, we have an issue with an order ({tk.get('order_id')}).\n"
                                        f"Product: {tk.get('product_name')}\n"
                                        f"Delivered item/key: {tk.get('delivered_item')}\n"
                                        f"Issue: {tk.get('issue_summary')}\n"
                                        "Please check the attached proof/details and provide a replacement or solution as soon as possible. Thank you!"
                                    )
                                    self._mongo_db["ai_support_config"].update_one(
                                        {"_id": "main"},
                                        {
                                            "$push": {
                                                "pending_sends": {
                                                    "target_id": int(user_id or 0),
                                                    "username": uname,
                                                    "text": sup_msg,
                                                    "proof_from_user_id": int(tk.get("customer_user_id") or 0),
                                                    "proof_msg_ids": [int(x) for x in (tk.get("proof_media_msg_ids") or []) if str(x).isdigit()][-6:],
                                                }
                                            },
                                            "$set": {"updated_at": now_iso},
                                        },
                                        upsert=True,
                                    )
                                    dispatched_tickets.append(str(tk["_id"]))
            except Exception:
                pass
        return dispatched_tickets

    def set_evolved_knowledge(self, items: list[dict], sync_mongo: bool = True) -> None:
        normalized: list[dict[str, str]] = []
        for idx, it in enumerate(items or []):
            if isinstance(it, str):
                txt = " ".join(it.split())[:380]
                if not txt:
                    continue
                normalized.append(
                    {
                        "id": f"k{idx + 1}",
                        "date": self._now_iso()[:10],
                        "category": "general",
                        "scope": "public",
                        "source": "sync",
                        "lesson": txt,
                    }
                )
            elif isinstance(it, dict):
                txt = " ".join(str(it.get("lesson") or "").split())[:380]
                if not txt:
                    continue
                sc = str(it.get("scope") or "public").strip().lower()
                normalized.append(
                    {
                        "id": str(it.get("id") or f"k{idx + 1}"),
                        "date": str(it.get("date") or self._now_iso()[:10])[:10],
                        "category": str(it.get("category") or "general")[:32],
                        "scope": sc if sc in {"public", "admin_only"} else "public",
                        "source": str(it.get("source") or "auto")[:24],
                        "lesson": txt,
                    }
                )
        normalized = normalized[-40:]
        payload = json.dumps(normalized, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('evolved_knowledge', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (payload,),
            )
        if sync_mongo and self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {"evolved_knowledge": normalized}}, upsert=True
                )
            except Exception:
                pass

    def get_evolved_knowledge(self, include_admin_only: bool = False) -> list[dict[str, str]]:
        raw = self._get_kv_json("evolved_knowledge", [])
        if not raw and self._mongo_db is not None:
            try:
                cfg = self._mongo_db["ai_support_config"].find_one({"_id": "main"}, {"evolved_knowledge": 1}) or {}
                raw = cfg.get("evolved_knowledge") or []
                if isinstance(raw, list) and raw:
                    self.set_evolved_knowledge(raw, sync_mongo=False)
            except Exception:
                raw = []
        out: list[dict[str, str]] = []
        if not isinstance(raw, list):
            return out
        for it in raw:
            if not isinstance(it, dict) or not str(it.get("lesson") or "").strip():
                continue
            sc = str(it.get("scope") or "public").lower()
            if not include_admin_only and sc == "admin_only":
                continue
            out.append({k: str(v) for k, v in it.items()})
        return out

    def upsert_evolved_lesson(
        self,
        lesson: str,
        category: str = "general",
        scope: str = "public",
        source: str = "auto",
    ) -> dict[str, str] | None:
        """Add or update a durable timestamped lesson without duplicates."""
        cleaned = " ".join((lesson or "").split())[:380]
        if len(cleaned) < 12:
            return None
        sc = scope.lower().strip() if scope else "public"
        if sc not in {"public", "admin_only"}:
            sc = "public"
        current = self.get_evolved_knowledge(include_admin_only=True)
        new_words = set(cleaned.lower().split())
        new_entry = {
            "id": f"k_{int(datetime.now(timezone.utc).timestamp() * 1000) % 100000000}",
            "date": self._now_iso()[:10],
            "category": (category or "general").strip()[:32],
            "scope": sc,
            "source": (source or "auto").strip()[:24],
            "lesson": cleaned,
        }
        updated: list[dict[str, str]] = []
        for item in current:
            existing_txt = item.get("lesson", "")
            old_words = set(existing_txt.lower().split())
            overlap = (len(new_words & old_words) / max(1, min(len(new_words), len(old_words))))
            if existing_txt.lower()[:40] == cleaned.lower()[:40] or overlap >= 0.72:
                continue
            updated.append(item)
        updated.append(new_entry)
        self.set_evolved_knowledge(updated[-40:], sync_mongo=True)
        return new_entry

    def remove_evolved_lesson(self, target: str) -> bool:
        t = (target or "").strip()
        if not t:
            return False
        current = self.get_evolved_knowledge(include_admin_only=True)
        kept: list[dict[str, str]] = []
        removed = False
        for idx, item in enumerate(current, start=1):
            if t == str(idx) or t == item.get("id") or t.lower() in item.get("lesson", "").lower():
                removed = True
                continue
            kept.append(item)
        if removed:
            self.set_evolved_knowledge(kept, sync_mongo=True)
        return removed

    def set_support_model_pref(self, model_name: str) -> None:
        cleaned = (model_name or "").strip() or "auto"
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('support_gemini_model', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (cleaned,),
            )

    def get_support_model_pref(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'support_gemini_model'"
        ).fetchone()
        return (row["value"] or "").strip() if row and row["value"] else ""

    def set_catalog_snapshot(self, summary: str) -> None:
        cleaned = (summary or "").strip()[:3000]
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('catalog_snapshot', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (cleaned,),
            )

    def get_catalog_snapshot(self) -> str:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'catalog_snapshot'"
        ).fetchone()
        return (row["value"] or "").strip() if row and row["value"] else ""

    def update_customer_evidence(
        self,
        user_id: int,
        wallet_proof_seen: bool = False,
        wallet_note: str = "",
        bot_user_id: Optional[int] = None,
        tx_id: str = "",
        proof_msg_id: Optional[int] = None,
    ) -> dict[str, object]:
        """Persist non-expiring payment proofs, visual proof msg IDs, and linked Bot IDs for a customer."""
        uid = int(user_id)
        key = f"cust_ev_{uid}"
        cur = self._get_kv_json(key, {})
        state: dict[str, object] = dict(cur) if isinstance(cur, dict) else {}
        now_iso = self._now_iso()
        if wallet_proof_seen:
            state["wallet_proof_at"] = now_iso
            if wallet_note:
                state["wallet_proof_note"] = str(wallet_note)[:220]
        if bot_user_id is not None and int(bot_user_id) > 0:
            state["bot_user_id"] = int(bot_user_id)
        tx_clean = str(tx_id or "").strip()
        if tx_clean:
            txs = list(state.get("tx_ids") or []) if isinstance(state.get("tx_ids"), list) else []
            if tx_clean not in txs:
                txs.append(tx_clean)
            state["tx_ids"] = txs[-15:]
        if proof_msg_id is not None and int(proof_msg_id) > 0:
            pids = [int(x) for x in (state.get("proof_media_msg_ids") or []) if str(x).isdigit()]
            pid_int = int(proof_msg_id)
            if pid_int not in pids:
                pids.append(pid_int)
            state["proof_media_msg_ids"] = pids[-10:]
            state["last_proof_media_at"] = now_iso
        state["updated_at"] = now_iso
        payload = json.dumps(state, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, payload),
            )
        if self._mongo_db is not None:
            try:
                mongo_upd: dict[str, object] = {"updated_at": now_iso}
                if wallet_proof_seen:
                    mongo_upd["wallet_proof_at"] = state.get("wallet_proof_at")
                    if wallet_note:
                        mongo_upd["wallet_proof_note"] = state.get("wallet_proof_note")
                if bot_user_id is not None and int(bot_user_id) > 0:
                    mongo_upd["bot_user_id"] = int(bot_user_id)
                if state.get("tx_ids"):
                    mongo_upd["known_tx_ids"] = state["tx_ids"]
                if state.get("proof_media_msg_ids"):
                    mongo_upd["proof_media_msg_ids"] = state["proof_media_msg_ids"]
                    mongo_upd["last_proof_media_at"] = state.get("last_proof_media_at", now_iso)
                self._mongo_db["ai_customers"].update_one(
                    {"user_id": uid}, {"$set": mongo_upd}, upsert=True
                )
            except Exception:
                pass
        return state

    def get_customer_evidence(self, user_id: int) -> dict[str, object]:
        uid = int(user_id)
        raw = self._get_kv_json(f"cust_ev_{uid}", {})
        state: dict[str, object] = dict(raw) if isinstance(raw, dict) else {}
        if not state and self._mongo_db is not None:
            try:
                doc = self._mongo_db["ai_customers"].find_one(
                    {"user_id": uid},
                    {"wallet_proof_at": 1, "wallet_proof_note": 1, "bot_user_id": 1, "known_tx_ids": 1, "proof_media_msg_ids": 1, "last_proof_media_at": 1},
                ) or {}
                if doc:
                    for k in ("wallet_proof_at", "wallet_proof_note", "bot_user_id", "last_proof_media_at"):
                        if doc.get(k) is not None:
                            state[k] = doc[k]
                    if doc.get("known_tx_ids"):
                        state["tx_ids"] = list(doc["known_tx_ids"])
                    if doc.get("proof_media_msg_ids"):
                        state["proof_media_msg_ids"] = list(doc["proof_media_msg_ids"])
            except Exception:
                pass
        return state

    def set_global_ai_enabled(self, enabled: bool) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES ('ai_enabled', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("1" if enabled else "0",),
            )

    def is_global_ai_enabled(self) -> bool:
        row = self._conn.execute(
            "SELECT value FROM kv_store WHERE key = 'ai_enabled'"
        ).fetchone()
        if not row:
            return True
        return row["value"] == "1"

    def _get_kv_json(self, key: str, default: object) -> object:
        row = self._conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
        if not row or not row["value"]:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return default

    def _set_kv_json(self, key: str, data: object) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, payload),
            )
        if self._mongo_db is not None:
            try:
                self._mongo_db["ai_support_config"].update_one(
                    {"_id": "main"}, {"$set": {key: data}}, upsert=True
                )
            except Exception:
                pass

    def _append_tracked_msg_id(self, key: str, user_id: int, tg_msg_id: int, limit: int = 800) -> None:
        if not tg_msg_id:
            return
        token = f"{int(user_id)}:{int(tg_msg_id)}"
        raw = self._get_kv_json(key, [])
        items: list[str] = [str(x) for x in raw] if isinstance(raw, list) else []
        if token not in items:
            items.append(token)
            items = items[-limit:]
            self._set_kv_json(key, items)

    def record_ai_sent_id(self, user_id: int, tg_msg_id: Optional[int]) -> None:
        if not tg_msg_id:
            return
        self._append_tracked_msg_id("ai_sent_msg_ids", user_id, tg_msg_id)
        uid_key = str(int(user_id))
        raw_min = self._get_kv_json("ai_tracked_min", {})
        min_map: dict[str, int] = dict(raw_min) if isinstance(raw_min, dict) else {}
        if uid_key not in min_map:
            min_map[uid_key] = int(tg_msg_id)
            self._set_kv_json("ai_tracked_min", min_map)
        if self._mongo_db is not None:
            try:
                self._mongo_db["ai_messages"].update_one(
                    {"user_id": int(user_id), "tg_msg_id": int(tg_msg_id)},
                    {"$set": {"sender_kind": "ai"}},
                )
            except Exception:
                pass

    def record_human_sent_id(self, user_id: int, tg_msg_id: Optional[int]) -> None:
        if not tg_msg_id:
            return
        self._append_tracked_msg_id("human_sent_msg_ids", user_id, tg_msg_id)
        if self._mongo_db is not None:
            try:
                self._mongo_db["ai_messages"].update_one(
                    {"user_id": int(user_id), "tg_msg_id": int(tg_msg_id)},
                    {"$set": {"sender_kind": "owner"}},
                )
            except Exception:
                pass

    def is_ai_sent_id(self, user_id: int, tg_msg_id: Optional[int]) -> bool:
        if not tg_msg_id:
            return False
        token = f"{int(user_id)}:{int(tg_msg_id)}"
        raw = self._get_kv_json("ai_sent_msg_ids", [])
        return isinstance(raw, list) and token in raw

    def get_last_ai_reply(self, user_id: int) -> str:
        """Return the most recent assistant message sent by the AI in this chat."""
        rows = self._conn.execute(
            "SELECT tg_msg_id, content FROM messages WHERE user_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 12",
            (int(user_id),),
        ).fetchall()
        for row in rows:
            mid = row["tg_msg_id"]
            if mid is not None and self.is_ai_sent_id(int(user_id), int(mid)):
                return str(row["content"] or "")
        return ""

    def is_human_owner_msg(self, user_id: int, tg_msg_id: Optional[int]) -> bool:
        if not tg_msg_id:
            return False
        token = f"{int(user_id)}:{int(tg_msg_id)}"
        human_raw = self._get_kv_json("human_sent_msg_ids", [])
        if isinstance(human_raw, list) and token in human_raw:
            return True
        if self.is_ai_sent_id(user_id, tg_msg_id):
            return False
        raw_min = self._get_kv_json("ai_tracked_min", {})
        if isinstance(raw_min, dict):
            min_id = raw_min.get(str(int(user_id)))
            if min_id is not None and int(tg_msg_id) > int(min_id):
                return True
        return False

    def upsert_customer(self, user_id: int, username: str, full_name: str) -> CustomerState:
        now = self._now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO customers (user_id, username, full_name, paused, escalated, last_seen)
                VALUES (?, ?, ?, 0, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    last_seen = excluded.last_seen
                """,
                (user_id, username, full_name, now),
            )
        state = self.get_customer(user_id)
        assert state is not None
        if self._mongo_db is not None:
            try:
                self._mongo_db["ai_customers"].update_one(
                    {"user_id": user_id},
                    {
                        "$set": {
                            "user_id": user_id,
                            "username": username,
                            "full_name": full_name,
                            "last_seen": now,
                        },
                        "$setOnInsert": {"paused": False, "escalated": False},
                    },
                    upsert=True,
                )
            except Exception:
                pass
        return state

    def get_customer(self, user_id: int) -> Optional[CustomerState]:
        row = self._conn.execute(
            "SELECT user_id, username, full_name, paused, escalated, last_seen FROM customers WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return None
        return CustomerState(
            user_id=row["user_id"],
            username=row["username"],
            full_name=row["full_name"],
            paused=bool(row["paused"]),
            escalated=bool(row["escalated"]),
            last_seen=row["last_seen"],
        )

    def set_customer_paused(self, user_id: int, paused: bool, escalated: Optional[bool] = None) -> None:
        with self._conn:
            if escalated is None:
                self._conn.execute(
                    "UPDATE customers SET paused = ? WHERE user_id = ?",
                    (1 if paused else 0, user_id),
                )
            else:
                self._conn.execute(
                    "UPDATE customers SET paused = ?, escalated = ? WHERE user_id = ?",
                    (1 if paused else 0, 1 if escalated else 0, user_id),
                )

    def add_message(
        self,
        user_id: int,
        role: str,
        content: str,
        tg_msg_id: Optional[int] = None,
        created_at: Optional[str] = None,
        sender_kind: str = "",
    ) -> bool:
        """Insert a message, ignoring duplicates if tg_msg_id already exists. Returns True if inserted."""
        ts = created_at or self._now_iso()
        inferred_kind = sender_kind or (
            "customer"
            if role == "user"
            else ("owner" if self.is_human_owner_msg(user_id, tg_msg_id) else ("ai" if self.is_ai_sent_id(user_id, tg_msg_id) else ""))
        )
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO messages (user_id, tg_msg_id, role, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, tg_msg_id, role, content, ts),
            )
            inserted = cur.rowcount > 0
        if self._mongo_db is not None:
            try:
                if inserted:
                    doc = {
                        "user_id": user_id,
                        "tg_msg_id": tg_msg_id,
                        "role": role,
                        "content": content,
                        "created_at": ts,
                    }
                    if inferred_kind:
                        doc["sender_kind"] = inferred_kind
                    self._mongo_db["ai_messages"].insert_one(doc)
                elif inferred_kind and tg_msg_id:
                    self._mongo_db["ai_messages"].update_one(
                        {"user_id": int(user_id), "tg_msg_id": int(tg_msg_id), "sender_kind": {"$exists": False}},
                        {"$set": {"sender_kind": inferred_kind}},
                    )
            except Exception:
                pass
        return inserted

    def get_recent_messages(self, user_id: int, limit: int) -> list[ChatMessage]:
        rows = self._conn.execute(
            """
            SELECT role, content, created_at
            FROM messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [
            ChatMessage(role=row["role"], content=row["content"], created_at=row["created_at"])
            for row in reversed(rows)
        ]

    def get_recent_support_examples(self, limit: int = 20) -> list[tuple[str, str]]:
        """Return recent substantive (customer_text, support_reply) pairs across all chats."""
        rows = self._conn.execute(
            """
            SELECT m1.content AS user_msg, m2.content AS assistant_msg
            FROM messages m2
            JOIN messages m1
              ON m1.user_id = m2.user_id
             AND m1.id = (
                 SELECT MAX(id) FROM messages
                 WHERE user_id = m2.user_id AND id < m2.id AND role = 'user'
             )
            WHERE m2.role = 'assistant'
              AND LENGTH(TRIM(m2.content)) >= 20
              AND LOWER(TRIM(m2.content)) NOT IN ('no need ty', 'no need to buy', 'hi', 'hello', 'ok', 'okay')
            ORDER BY m2.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [(row["user_msg"], row["assistant_msg"]) for row in reversed(rows)]

    def list_escalated_customers(self, limit: int = 20) -> list[CustomerState]:
        rows = self._conn.execute(
            """
            SELECT user_id, username, full_name, paused, escalated, last_seen
            FROM customers
            WHERE escalated = 1 OR paused = 1
            ORDER BY last_seen DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            CustomerState(
                user_id=row["user_id"],
                username=row["username"],
                full_name=row["full_name"],
                paused=bool(row["paused"]),
                escalated=bool(row["escalated"]),
                last_seen=row["last_seen"],
            )
            for row in rows
        ]

    def has_indexed_supplier_file(self, chat_id: int, tg_msg_id: int) -> bool:
        if self._mongo_db is None or not tg_msg_id:
            return False
        try:
            return bool(
                self._mongo_db["ai_supplier_files"].find_one(
                    {"chat_id": int(chat_id), "tg_msg_id": int(tg_msg_id)},
                    {"_id": 1},
                )
            )
        except Exception:
            return False

    def index_supplier_file(
        self,
        chat_id: int,
        username: str,
        name: str,
        file_name: str,
        content: str,
        tg_msg_id: int,
    ) -> None:
        if self._mongo_db is None or not content.strip():
            return
        try:
            self._mongo_db["ai_supplier_files"].update_one(
                {"chat_id": chat_id, "tg_msg_id": tg_msg_id},
                {
                    "$set": {
                        "chat_id": chat_id,
                        "username": username,
                        "name": name,
                        "file_name": file_name,
                        "content": content[:200_000],
                        "updated_at": self._now_iso(),
                    }
                },
                upsert=True,
            )
        except Exception:
            pass

    def search_supplier_files(self, query: str, limit: int = 5) -> list[dict]:
        if self._mongo_db is None or not query.strip():
            return []
        try:
            import re
            rx = {"$regex": re.escape(query.strip()), "$options": "i"}
            out = []
            for doc in self._mongo_db["ai_supplier_files"].find({"content": rx}).limit(limit):
                text = str(doc.get("content") or "")
                idx = text.lower().find(query.strip().lower())
                start = max(0, idx - 120)
                snippet = text[start : start + 350]
                out.append(
                    {
                        "source": f"txt_file:{doc.get('file_name','')}",
                        "chat_id": doc.get("chat_id"),
                        "username": f"@{doc['username']}" if doc.get("username") else "",
                        "name": doc.get("name") or "",
                        "outgoing": False,
                        "date": doc.get("updated_at") or "",
                        "text": snippet,
                    }
                )
            return out
        except Exception:
            return []

    def get_stats(self) -> dict[str, int]:
        customers_count = self._conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        messages_count = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        paused_count = self._conn.execute(
            "SELECT COUNT(*) FROM customers WHERE paused = 1"
        ).fetchone()[0]
        return {
            "customers": customers_count,
            "messages": messages_count,
            "paused_or_escalated": paused_count,
        }
