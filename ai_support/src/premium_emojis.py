"""Telegram Premium custom-emoji catalog, live pack lookup, Vision logo matching, and message entity rendering."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from telethon.extensions import html as tg_html
from telethon.tl import functions, types

logger = logging.getLogger(__name__)

_EMOJI_STOP = frozenset(
    """
    pro premium plus month months year years yr yrs m d day days week weeks trial full access account accounts
    private shared family personal business team edu student gift link code coupon key keys cdk nw fw dw warranty
    new old the and with for of lifetime annual monthly upgrade subscription sub plan standard basic ultimate super
    max lite mini one global region activation via own your email mail login seat seats slot panel admin credits
    credit api hd 4k chat bot token tokens billion ready made redeem official original instant fast domain power
    ultra add amily
    """.split()
)

_EMOJI_ALIAS: dict[str, str] = {
    "openai": "chatgpt",
    "gpt": "chatgpt",
    "gpt4": "chatgpt",
    "gpt4o": "chatgpt",
    "gpt5": "chatgpt",
    "codex": "chatgpt",
    "sora": "chatgpt",
    "dalle": "chatgpt",
    "anthropic": "claude",
    "opus": "claude",
    "sonnet": "claude",
    "xai": "grok",
    "supergrok": "grok",
    "bard": "gemini",
    "veo3": "veo",
    "veo4": "veo",
    "elevan": "elevenlabs",
    "elevanlabs": "elevenlabs",
    "higgsflied": "higgsfield",
    "youtubepremium": "youtube",
    "msoffice": "microsoft",
    "office": "microsoft",
    "nord": "nordvpn",
    "express": "expressvpn",
    "hma": "hmavpn",
    "hama": "hmavpn",
    "panda": "pandavpn",
    "hotspot": "hotspotshield",
    "lovableai": "lovable",
    "canvapro": "canva",
    "capcutpro": "capcut",
}

# Clean Unicode emoji -> normalized fallback key (strip variation selector U+FE0F)
def normalize_unicode_emoji(raw: str) -> str:
    return (raw or "").replace("\ufe0f", "").strip()


def extract_brand_tokens(name: str) -> list[str]:
    """Extract normalized brand tokens aligned with Lara-store's _emoji_tokens rules."""
    raw = str(name or "").lower()
    raw = re.sub(r"chat\s*[-_ ]?\s*gpt", "chatgpt", raw)
    raw = re.sub(r"\bgpt\s*-\s*(\d)", r"gpt\1", raw)
    raw = re.sub(r"\bveo\s*(\d)", r"veo\1", raw)
    raw = re.sub(r"nord\s+vpn", "nordvpn", raw)
    raw = re.sub(r"panda\s+vpn", "pandavpn", raw)
    raw = re.sub(r"express\s+vpn", "expressvpn", raw)
    raw = re.sub(r"hotspot\s+shield", "hotspotshield", raw)
    out: list[str] = []
    for tok in re.findall(r"[a-z][a-z0-9+]*", raw):
        t = tok.strip("+")
        t = _EMOJI_ALIAS.get(t, t)
        if t not in _EMOJI_STOP and not re.fullmatch(r"\d+[a-z]{0,3}", t) and (len(t) >= 3 or t == "x"):
            if t not in out:
                out.append(t)
    return out


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def build_emoji_catalog_from_db(db: Any) -> tuple[dict[str, int], dict[str, int]]:
    """Build (ui_char -> doc_id, brand_key -> doc_id) maps from shop_db collections."""
    ui_votes: dict[str, dict[int, int]] = {}
    brand_votes: dict[str, dict[int, int]] = {}

    if db is None:
        return {}, {}

    # 1. Existing UI custom emojis from custom_texts & custom_buttons
    try:
        for col_name in ("custom_texts", "custom_buttons"):
            for doc in db[col_name].find({}):
                txt = str(doc.get("text") or doc.get("value") or "")
                for eid_s, ch_raw in re.findall(r'<tg-emoji\s+emoji-id="(\d+)"[^>]*>(.*?)</tg-emoji>', txt):
                    ch_clean = normalize_unicode_emoji(re.sub(r"<[^>]+>", "", ch_raw))
                    if ch_clean and eid_s.isdigit():
                        eid = int(eid_s)
                        ui_votes.setdefault(ch_clean, {})
                        ui_votes[ch_clean][eid] = ui_votes[ch_clean].get(eid, 0) + 1
    except Exception as exc:
        logger.debug("UI emoji scan error: %s", exc)

    # 2. Existing brand emojis from products / ext_products / cgpt_products (excluding generic category fallbacks)
    try:
        srcs: list[tuple[str, str, int]] = []
        for p in db["products"].find(
            {"custom_emoji_id": {"$nin": [None, ""]}, "custom_emoji_fallback": {"$ne": True}},
            {"name_en": 1, "name_ar": 1, "name": 1, "custom_emoji_id": 1},
        ):
            eid_s = str(p.get("custom_emoji_id") or "").strip()
            if eid_s.isdigit():
                srcs.append((str(p.get("name_en") or p.get("name_ar") or p.get("name") or ""), eid_s, 3))
        for ep in db["ext_products"].find(
            {"emoji_id": {"$nin": [None, ""]}, "emoji_auto": {"$ne": True}, "emoji_fallback": {"$ne": True}},
            {"name": 1, "emoji_id": 1},
        ):
            eid_s = str(ep.get("emoji_id") or "").strip()
            if eid_s.isdigit():
                srcs.append((str(ep.get("name") or ""), eid_s, 2))
        for cg in db["cgpt_products"].find({"custom_emoji_id": {"$nin": [None, ""]}}, {"name": 1, "custom_emoji_id": 1}):
            eid_s = str(cg.get("custom_emoji_id") or "").strip()
            if eid_s.isdigit():
                srcs.append((str(cg.get("name") or "chatgpt"), eid_s, 3))

        for nm, eid_s, weight in srcs:
            eid = int(eid_s)
            for tok in extract_brand_tokens(nm)[:2]:
                brand_votes.setdefault(tok, {})
                brand_votes[tok][eid] = brand_votes[tok].get(eid, 0) + weight
    except Exception as exc:
        logger.debug("Product emoji scan error: %s", exc)

    # 3. Cached synced emojis from ai_custom_emojis (UI + Brand)
    try:
        for doc in db["ai_custom_emojis"].find({}):
            eid_s = str(doc.get("custom_emoji_id") or "").strip()
            if not eid_s.isdigit():
                continue
            eid = int(eid_s)
            kind = str(doc.get("kind") or "")
            alt_c = normalize_unicode_emoji(str(doc.get("alt") or ""))
            weight = int(doc.get("priority") or 4)
            if kind == "ui" and alt_c:
                ui_votes.setdefault(alt_c, {})
                ui_votes[alt_c][eid] = ui_votes[alt_c].get(eid, 0) + weight
            for bk in doc.get("brand_keys") or []:
                b_norm = _EMOJI_ALIAS.get(str(bk).lower().strip(), str(bk).lower().strip())
                if b_norm:
                    brand_votes.setdefault(b_norm, {})
                    brand_votes[b_norm][eid] = brand_votes[b_norm].get(eid, 0) + weight
    except Exception as exc:
        logger.debug("ai_custom_emojis scan error: %s", exc)

    ui_map = {ch: max(counts, key=counts.get) for ch, counts in ui_votes.items() if counts}
    brand_map = {bk: max(counts, key=counts.get) for bk, counts in brand_votes.items() if counts}
    return ui_map, brand_map


_CATEGORY_FALLBACK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"\b(?:vpn|proxy|shield|nord\w*|panda\w*|hotspot\w*|express\w*|surfshark|ipvanish|mullvad)\b", ("🛡", "🔒", "⚡", "📦")),
    (r"\b(?:ai|gpt\w*|claude|gemini|grok|kiro|veo\w*|sora|codex|cursor|bolt|lovable|api|bot|code|dev|token|credits?)\b", ("🤖", "🚀", "⚡", "✨", "💎")),
    (r"\b(?:suno|udio|music|audio|video|film|tv|stream|netflix|spotify|capcut|canva|figma|design|photo|editing)\b", ("🔥", "✨", "🎉", "💎", "📦")),
    (r"\b(?:mail|gmail|outlook|hotmail|proton|verify|verification|otp|sms|phone|number|gift|card|key|coupon)\b", ("✉", "📩", "🎁", "📦")),
)


def pick_category_fallback_emoji(product_name: str, ui_map: dict[str, int]) -> Optional[tuple[str, str]]:
    """Pick an appropriate verified Premium category icon when no exact brand logo exists (never random wrong brand)."""
    if not ui_map:
        return None
    low = str(product_name or "").lower()
    for rx, choices in _CATEGORY_FALLBACK_RULES:
        if re.search(rx, low):
            for ch in choices:
                eid = ui_map.get(normalize_unicode_emoji(ch))
                if eid:
                    return str(eid), ch
    for ch in ("💎", "✨", "📦", "🛍", "🔥", "🚀"):
        eid = ui_map.get(normalize_unicode_emoji(ch))
        if eid:
            return str(eid), ch
    return None


_PROTECTED_SPAN_RE = re.compile(
    r"(`[^`\n]+`|https?://\S+|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:\|\S+)?|@[A-Za-z0-9_]{3,})"
)

_UNICODE_CLUSTER_RE = re.compile(
    r"(?:[\U0001F1E6-\U0001F1FF]{2}|"
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF][\uFE0F\u200D\U0001F3FB-\U0001F3FF\U0001F300-\U0001FAFF\u2600-\u27BF]*)"
)

_BRAND_WORD_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9+_-]{2,24})\b")


def apply_premium_emoji_entities(
    text: str,
    ui_map: dict[str, int],
    brand_map: dict[str, int],
    *,
    allow_brand_prefix: bool = True,
    max_entities: int = 8,
    max_brand_prefixes: int = 2,
) -> tuple[str, Optional[list[types.TypeMessageEntity]]]:
    """Attach verified Telegram Premium MessageEntityCustomEmoji entities without corrupting URLs/codes/emails."""
    raw = str(text or "")
    if not raw or (not ui_map and not brand_map):
        return raw, None

    valid_ids: set[int] = set(ui_map.values()) | set(brand_map.values())

    # If text contains explicit <tg-emoji emoji-id="...">X</tg-emoji> tags, validate IDs first
    if "<tg-emoji" in raw:
        def _keep_or_strip(m: re.Match[str]) -> str:
            eid_s, inner = m.group(1), m.group(2)
            if eid_s.isdigit() and int(eid_s) in valid_ids:
                return m.group(0)
            return re.sub(r"<[^>]+>", "", inner)

        cleaned_tags = re.sub(
            r'<tg-emoji\s+emoji-id="(\d+)"[^>]*>(.*?)</tg-emoji>',
            _keep_or_strip,
            raw,
            flags=re.IGNORECASE | re.DOTALL,
        )
        # Escape any non-tg-emoji angle brackets before tg_html.parse if safe tags present
        if "<tg-emoji" in cleaned_tags:
            try:
                parsed_txt, parsed_ents = tg_html.parse(cleaned_tags)
                pre_custom = [e for e in parsed_ents if isinstance(e, types.MessageEntityCustomEmoji)]
                if pre_custom:
                    return parsed_txt, parsed_ents
            except Exception:
                raw = re.sub(r"</?tg-emoji[^>]*>", "", cleaned_tags)
        else:
            raw = cleaned_tags

    # Protect URLs, backticks, emails/credentials, and @handles using split segments
    parts = _PROTECTED_SPAN_RE.split(raw)
    out_chunks: list[str] = []
    entities: list[types.TypeMessageEntity] = []
    running_u16 = 0
    brand_used: set[str] = set()
    brand_inserted = 0

    sparkle_char = "✨"

    for idx, seg in enumerate(parts):
        if not seg:
            continue
        is_protected = (idx % 2 == 1)
        if is_protected:
            out_chunks.append(seg)
            running_u16 += utf16_len(seg)
            continue

        # Process unprotected prose: attach UI emojis and up to max_brand_prefixes brand logo prefixes
        pos = 0
        # Collect candidate tokens (Unicode emojis OR standalone brand words) sorted by start position
        events_list: list[tuple[int, int, str, int]] = []  # (start, end, kind, doc_id)
        occupied: list[tuple[int, int]] = []

        for em in _UNICODE_CLUSTER_RE.finditer(seg):
            norm = normalize_unicode_emoji(em.group(0))
            doc_id = ui_map.get(norm)
            if doc_id:
                events_list.append((em.start(), em.end(), "ui", doc_id))
                occupied.append((em.start(), em.end()))

        if allow_brand_prefix and brand_map and brand_inserted < max_brand_prefixes:
            for bm in _BRAND_WORD_RE.finditer(seg):
                st, en = bm.span()
                if any(o_st <= st < o_en for o_st, o_en in occupied):
                    continue
                word_low = bm.group(1).lower().strip("_-")
                norm_brand = _EMOJI_ALIAS.get(word_low, word_low)
                if norm_brand in brand_map and norm_brand not in brand_used and len(brand_used) < max_brand_prefixes:
                    # Do not insert right after an already existing emoji or word-prefix
                    lookback = seg[max(0, st - 4) : st]
                    if _UNICODE_CLUSTER_RE.search(lookback):
                        brand_used.add(norm_brand)
                        continue
                    events_list.append((st, st, "brand", brand_map[norm_brand]))
                    brand_used.add(norm_brand)

        events_list.sort(key=lambda x: (x[0], 0 if x[2] == "ui" else 1))
        for st, en, kind, doc_id in events_list:
            if len(entities) >= max_entities:
                break
            if st < pos:
                continue
            if st > pos:
                gap = seg[pos:st]
                out_chunks.append(gap)
                running_u16 += utf16_len(gap)
            if kind == "ui":
                matched_txt = seg[st:en]
                u_len = utf16_len(matched_txt)
                out_chunks.append(matched_txt)
                entities.append(types.MessageEntityCustomEmoji(offset=running_u16, length=u_len, document_id=int(doc_id)))
                running_u16 += u_len
                pos = en
            else:
                if brand_inserted >= max_brand_prefixes:
                    pos = st
                    continue
                prefix_tok = f"{sparkle_char} "
                char_len = utf16_len(sparkle_char)
                out_chunks.append(prefix_tok)
                entities.append(types.MessageEntityCustomEmoji(offset=running_u16, length=char_len, document_id=int(doc_id)))
                running_u16 += utf16_len(prefix_tok)
                brand_inserted += 1
                pos = st

        if pos < len(seg):
            tail = seg[pos:]
            out_chunks.append(tail)
            running_u16 += utf16_len(tail)

    if not entities:
        return raw, None
    return "".join(out_chunks), entities


def _pick_image_bytes_and_mime(doc: Any, dl_bytes: bytes) -> tuple[Optional[bytes], str]:
    if not dl_bytes or len(dl_bytes) > 700_000:
        return None, ""
    mime = str(getattr(doc, "mime_type", "") or "").lower()
    if dl_bytes.startswith(b"\x89PNG"):
        return dl_bytes, "image/png"
    if dl_bytes.startswith(b"\xff\xd8\xff"):
        return dl_bytes, "image/jpeg"
    if dl_bytes.startswith(b"RIFF") and b"WEBP" in dl_bytes[:16]:
        return dl_bytes, "image/webp"
    if mime in ("image/webp", "image/png", "image/jpeg"):
        return dl_bytes, mime
    return None, ""


async def _vision_match_brand_logos(
    ai_client: Any,
    missing_brands: list[str],
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Ask Gemini multimodal Vision to inspect downloaded Telegram custom emoji logos against target brands."""
    if ai_client is None or not candidates or not missing_brands:
        return []
    # Only supported on Gemini client methods currently
    if getattr(ai_client, "_provider", "") != "gemini":
        return []
    keys = list(getattr(ai_client, "_api_keys", []) or [])
    if not keys:
        return []

    parts: list[dict[str, Any]] = [
        {
            "text": (
                "You inspect Telegram custom emoji brand/logo images for a digital store.\n"
                f"Target missing brands/products: {json.dumps(missing_brands, ensure_ascii=False)}\n"
                "Below are candidate custom emoji images with their integer index, pack title, fallback emoji, and keywords.\n"
                "Return ONLY valid JSON list of confident visual matches (NO guesses, NO unrelated icons!):\n"
                '[{"brand": "<exact brand from target list>", "candidate_index": <int>, "confidence": "high"|"medium", "visual_note": "<short description of logo>"}]\n'
                "Only include confidence='high' when the emoji artwork CLEARLY shows that exact brand's logo or name!"
            )
        }
    ]
    valid_cands: list[dict[str, Any]] = []
    for idx, c in enumerate(candidates[:12]):
        img_bytes = c.get("image_bytes")
        mime = c.get("image_mime")
        if not img_bytes or not mime:
            continue
        c_idx = len(valid_cands)
        valid_cands.append(c)
        parts.append(
            {
                "text": (
                    f"Image #{c_idx}: pack={c.get('pack_title', '')!r}, "
                    f"alt={c.get('alt', '')!r}, keywords={c.get('keywords', [])!r}"
                )
            }
        )
        parts.append(
            {
                "inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(img_bytes).decode("ascii"),
                }
            }
        )
    if not valid_cands:
        return []

    try:
        raw_parts = await ai_client._gemini_contents_call(
            "You are a precise brand-logo visual classifier. Output raw JSON array only.",
            [{"role": "user", "parts": parts}],
            tools=None,
            temperature=0.0,
        )
        raw_txt = "".join(str(p.get("text") or "") for p in raw_parts if isinstance(p, dict) and p.get("text"))
        m = re.search(r"\[.*\]", raw_txt, flags=re.DOTALL)
        if not m:
            return []
        parsed = json.loads(m.group(0))
        if not isinstance(parsed, list):
            return []
        target_set = {str(b or "").strip().lower() for b in missing_brands}
        matched: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            if str(item.get("confidence") or "").lower() != "high":
                continue
            ci = item.get("candidate_index")
            brand = str(item.get("brand") or "").strip().lower()
            if isinstance(ci, int) and 0 <= ci < len(valid_cands) and brand in target_set:
                cand = valid_cands[ci]
                matched.append(
                    {
                        "brand": brand,
                        "document_id": str(cand["document_id"]),
                        "alt": str(cand.get("alt") or "✨"),
                        "pack_title": str(cand.get("pack_title") or ""),
                        "visual_note": str(item.get("visual_note") or "")[:120],
                    }
                )
        return matched
    except Exception as exc:
        logger.debug("Vision brand emoji match skipped/failed: %s", exc)
        return []


class PremiumEmojiSyncManager:
    """Syncs @LARA_V2's Telegram Premium emoji packs into shop_db and auto-fills missing product emojis."""

    def __init__(self) -> None:
        self._last_sync_at: Optional[datetime] = None
        self._brand_cooldown_until: dict[str, datetime] = {}

    async def sync_catalog_and_missing_products(
        self,
        client: Any,
        db: Any,
        ai_client: Any = None,
        *,
        force: bool = False,
        max_brands_per_run: int = 6,
    ) -> dict[str, Any]:
        if client is None or db is None:
            return {"ok": False, "error": "missing client or db"}

        now = datetime.now(timezone.utc)
        if not force and self._last_sync_at and (now - self._last_sync_at) < timedelta(hours=4):
            return {"ok": True, "skipped": "cooldown"}

        # 1. Seed existing verified UI & product brand emojis from shop_db so runtime is always warm
        ui_map, brand_map = await asyncio.to_thread(build_emoji_catalog_from_db, db)
        now_iso = now.isoformat()
        for ch, doc_id in ui_map.items():
            await asyncio.to_thread(
                lambda c=ch, d=doc_id: db["ai_custom_emojis"].update_one(
                    {"_id": f"ui:{c}"},
                    {"$set": {"custom_emoji_id": str(d), "kind": "ui", "alt": c, "priority": 5, "updated_at": now_iso}},
                    upsert=True,
                )
            )
        for bk, doc_id in brand_map.items():
            await asyncio.to_thread(
                lambda b=bk, d=doc_id: db["ai_custom_emojis"].update_one(
                    {"_id": f"brand:{b}"},
                    {"$set": {"custom_emoji_id": str(d), "kind": "brand", "brand_keys": [b], "priority": 5, "updated_at": now_iso}},
                    upsert=True,
                )
            )

        # 2. Scan installed custom emoji packs on @LARA_V2 account
        installed_items: list[dict[str, Any]] = []
        try:
            emoji_res = await client(functions.messages.GetEmojiStickersRequest(hash=0))
            sets = list(getattr(emoji_res, "sets", []) or [])
            for s in sets[:18]:
                s_id = getattr(s, "id", None)
                s_hash = getattr(s, "access_hash", None)
                if not s_id or s_hash is None:
                    continue
                try:
                    full_set = await client(
                        functions.messages.GetStickerSetRequest(
                            stickerset=types.InputStickerSetID(id=s_id, access_hash=s_hash),
                            hash=0,
                        )
                    )
                    installed_items.extend(self._extract_set_entries(full_set))
                except Exception:
                    continue
        except Exception as exc:
            logger.debug("GetEmojiStickersRequest skipped: %s", exc)

        # Index any installed emojis that carry explicit UI alt or clear keyword/brand metadata
        for it in installed_items:
            alt_c = normalize_unicode_emoji(it.get("alt") or "")
            doc_id_s = str(it["document_id"])
            kws = [str(k).lower().strip() for k in (it.get("keywords") or []) if str(k).strip()]
            # Seed UI emojis from installed packs if missing
            if alt_c and alt_c not in ui_map and len(alt_c) <= 4:
                await asyncio.to_thread(
                    lambda c=alt_c, d=doc_id_s, pt=it.get("pack_title", ""): db["ai_custom_emojis"].update_one(
                        {"_id": f"ui:{c}"},
                        {"$setOnInsert": {"custom_emoji_id": d, "kind": "ui", "alt": c, "pack_title": pt, "priority": 2, "updated_at": now_iso}},
                        upsert=True,
                    )
                )
            # Match obvious single-brand keywords right away
            for kw in kws:
                for tok in extract_brand_tokens(kw):
                    if tok not in brand_map:
                        brand_map[tok] = int(doc_id_s)
                        await asyncio.to_thread(
                            lambda b=tok, d=doc_id_s, a=alt_c, pt=it.get("pack_title", ""): db["ai_custom_emojis"].update_one(
                                {"_id": f"brand:{b}"},
                                {"$set": {"custom_emoji_id": d, "kind": "brand", "brand_keys": [b], "alt": a or "✨", "pack_title": pt, "verified_by": "telegram_keyword", "priority": 4, "updated_at": now_iso}},
                                upsert=True,
                            )
                        )

        # 3. Find products in db.products and db.ext_products lacking an exact brand emoji (empty or category fallback)
        missing_local = await asyncio.to_thread(
            lambda: list(
                db["products"].find(
                    {
                        "emoji_edited": {"$ne": True},
                        "$or": [
                            {"custom_emoji_id": None},
                            {"custom_emoji_id": ""},
                            {"custom_emoji_id": {"$exists": False}},
                            {"custom_emoji_fallback": True},
                        ],
                    },
                    {"_id": 1, "id": 1, "name_ar": 1, "name_en": 1, "name": 1, "custom_emoji_id": 1, "custom_emoji_fallback": 1},
                )
            )
        )
        missing_ext = await asyncio.to_thread(
            lambda: list(
                db["ext_products"].find(
                    {
                        "emoji_edited": {"$ne": True},
                        "$or": [
                            {"emoji_id": None},
                            {"emoji_id": ""},
                            {"emoji_id": {"$exists": False}},
                            {"emoji_fallback": True},
                        ],
                    },
                    {"_id": 1, "ext_id": 1, "name": 1, "emoji_id": 1, "emoji_fallback": 1},
                )
            )
        )

        # First pass: apply any already-known brand_map match immediately (upgrading empty or fallback)
        updated_local = 0
        updated_ext = 0
        still_missing_brands: dict[str, str] = {}  # brand_tok -> representative product name
        matched_local_ids: set[Any] = set()
        matched_ext_ids: set[Any] = set()

        for p in missing_local:
            nm = str(p.get("name_en") or p.get("name_ar") or p.get("name") or "")
            toks = extract_brand_tokens(nm)
            matched_id = next((brand_map[t] for t in toks if t in brand_map), None)
            if matched_id:
                await asyncio.to_thread(
                    lambda pid=p["_id"], eid=str(matched_id): db["products"].update_one(
                        {"_id": pid, "emoji_edited": {"$ne": True}},
                        {"$set": {"custom_emoji_id": eid, "custom_emoji_auto": True, "custom_emoji_fallback": False}},
                    )
                )
                matched_local_ids.add(p["_id"])
                updated_local += 1
            elif toks:
                bt = toks[0]
                if force or now >= self._brand_cooldown_until.get(bt, datetime.min.replace(tzinfo=timezone.utc)):
                    still_missing_brands.setdefault(bt, nm)

        for ep in missing_ext:
            nm = str(ep.get("name") or "")
            toks = extract_brand_tokens(nm)
            matched_id = next((brand_map[t] for t in toks if t in brand_map), None)
            if matched_id:
                await asyncio.to_thread(
                    lambda epid=ep["_id"], eid=str(matched_id): db["ext_products"].update_one(
                        {"_id": epid, "emoji_edited": {"$ne": True}},
                        {"$set": {"emoji_id": eid, "emoji_auto": True, "emoji_fallback": False}},
                    )
                )
                matched_ext_ids.add(ep["_id"])
                updated_ext += 1
            elif toks:
                bt = toks[0]
                if force or now >= self._brand_cooldown_until.get(bt, datetime.min.replace(tzinfo=timezone.utc)):
                    still_missing_brands.setdefault(bt, nm)

        newly_discovered: list[dict[str, Any]] = []
        # 4. For genuinely missing brands, inspect @LARA_V2 installed logo sets + search Telegram custom emoji packs + verify logo visually
        brand_queue = list(still_missing_brands.items())[:max_brands_per_run]
        for b_tok, sample_name in brand_queue:
            self._brand_cooldown_until[b_tok] = now + timedelta(hours=6)
            found_match = await self._find_brand_emoji_via_telegram(
                client=client,
                ai_client=ai_client,
                brand_token=b_tok,
                sample_name=sample_name,
                installed_items=installed_items,
            )
            if not found_match:
                continue
            eid_s = str(found_match["document_id"])
            alt_c = str(found_match.get("alt") or "✨")
            brand_map[b_tok] = int(eid_s)
            brand_keys_all = sorted({b_tok} | {k for k, v in _EMOJI_ALIAS.items() if v == b_tok})
            await asyncio.to_thread(
                lambda b=b_tok, bks=brand_keys_all, d=eid_s, a=alt_c, pt=found_match.get("pack_title", ""), vn=found_match.get("visual_note", ""): db["ai_custom_emojis"].update_one(
                    {"_id": f"brand:{b}"},
                    {
                        "$set": {
                            "custom_emoji_id": d,
                            "kind": "brand",
                            "brand_keys": bks,
                            "alt": a,
                            "pack_title": pt,
                            "visual_note": vn,
                            "verified_by": found_match.get("verified_by", "telegram_vision"),
                            "priority": 5,
                            "updated_at": now_iso,
                        }
                    },
                    upsert=True,
                )
            )
            newly_discovered.append({"brand": b_tok, "sample_product": sample_name, "custom_emoji_id": eid_s, "alt": alt_c})

            # Apply immediately to matching missing local & ext products
            for p in missing_local:
                nm = str(p.get("name_en") or p.get("name_ar") or p.get("name") or "")
                if b_tok in extract_brand_tokens(nm):
                    await asyncio.to_thread(
                        lambda pid=p["_id"], eid=eid_s: db["products"].update_one(
                            {"_id": pid, "emoji_edited": {"$ne": True}},
                            {"$set": {"custom_emoji_id": eid, "custom_emoji_auto": True, "custom_emoji_fallback": False}},
                        )
                    )
                    matched_local_ids.add(p["_id"])
                    updated_local += 1
            for ep in missing_ext:
                nm = str(ep.get("name") or "")
                if b_tok in extract_brand_tokens(nm):
                    await asyncio.to_thread(
                        lambda epid=ep["_id"], eid=eid_s, ac=alt_c: db["ext_products"].update_one(
                            {"_id": epid, "emoji_edited": {"$ne": True}},
                            {"$set": {"emoji_id": eid, "emoji_auto": True, "emoji_char": ac, "emoji_fallback": False}},
                        )
                    )
                    matched_ext_ids.add(ep["_id"])
                    updated_ext += 1

        # 5. Category fallback ONLY for products still without any emoji after exact brand lookup
        fallback_local, fallback_ext = 0, 0
        for p in missing_local:
            if p["_id"] in matched_local_ids or p.get("custom_emoji_id"):
                continue
            nm = str(p.get("name_en") or p.get("name_ar") or p.get("name") or "")
            fb = pick_category_fallback_emoji(nm, ui_map)
            if fb:
                fb_eid, _ = fb
                await asyncio.to_thread(
                    lambda pid=p["_id"], eid=fb_eid: db["products"].update_one(
                        {"_id": pid, "emoji_edited": {"$ne": True}},
                        {"$set": {"custom_emoji_id": eid, "custom_emoji_auto": True, "custom_emoji_fallback": True}},
                    )
                )
                fallback_local += 1

        for ep in missing_ext:
            if ep["_id"] in matched_ext_ids or ep.get("emoji_id"):
                continue
            nm = str(ep.get("name") or "")
            fb = pick_category_fallback_emoji(nm, ui_map)
            if fb:
                fb_eid, fb_ch = fb
                await asyncio.to_thread(
                    lambda epid=ep["_id"], eid=fb_eid, ac=fb_ch: db["ext_products"].update_one(
                        {"_id": epid, "emoji_edited": {"$ne": True}},
                        {"$set": {"emoji_id": eid, "emoji_auto": True, "emoji_char": ac, "emoji_fallback": True}},
                    )
                )
                fallback_ext += 1

        self._last_sync_at = now
        return {
            "ok": True,
            "ui_count": len(ui_map),
            "brand_count": len(brand_map),
            "updated_local": updated_local,
            "updated_ext": updated_ext,
            "fallback_local": fallback_local,
            "fallback_ext": fallback_ext,
            "newly_discovered": newly_discovered,
            "remaining_unmatched_brands": sorted(set(still_missing_brands.keys()) - {d["brand"] for d in newly_discovered}),
        }

    @staticmethod
    def _extract_set_entries(full_set: Any) -> list[dict[str, Any]]:
        s_obj = getattr(full_set, "set", None)
        p_title = str(getattr(s_obj, "title", "") or "")
        p_short = str(getattr(s_obj, "short_name", "") or "")
        doc_alt: dict[int, str] = {}
        for pk in getattr(full_set, "packs", []) or []:
            em = str(getattr(pk, "emoticon", "") or "")
            for did in getattr(pk, "documents", []) or []:
                doc_alt.setdefault(int(did), em)
        doc_kw: dict[int, list[str]] = {}
        for kw in getattr(full_set, "keywords", []) or []:
            did = int(getattr(kw, "document_id", 0) or 0)
            kws = [str(w) for w in (getattr(kw, "keyword", []) or []) if w]
            if did and kws:
                doc_kw[did] = kws
        out: list[dict[str, Any]] = []
        for doc in getattr(full_set, "documents", []) or []:
            did = int(getattr(doc, "id", 0) or 0)
            if not did:
                continue
            out.append(
                {
                    "document_id": did,
                    "doc": doc,
                    "alt": doc_alt.get(did, "✨"),
                    "keywords": doc_kw.get(did, []),
                    "pack_title": p_title,
                    "pack_short": p_short,
                }
            )
        return out

    async def _find_brand_emoji_via_telegram(
        self,
        *,
        client: Any,
        ai_client: Any,
        brand_token: str,
        sample_name: str,
        installed_items: list[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        b_low = brand_token.lower().strip()
        cand_direct: list[dict[str, Any]] = []
        cand_search: list[dict[str, Any]] = []
        cand_generic_installed: list[dict[str, Any]] = []
        seen_ids: set[int] = set()

        def _tagged_other_brand(it_kws: list[str]) -> bool:
            if not it_kws:
                return False
            kw_toks = {t for k in it_kws for t in extract_brand_tokens(k)}
            return bool(kw_toks) and (b_low not in kw_toks)

        # 1. Exact keyword or focused pack-title match from @LARA_V2 installed packs first
        for it in installed_items:
            pt = str(it.get("pack_title") or "").lower()
            kws = [str(k).lower() for k in (it.get("keywords") or [])]
            if any(b_low in extract_brand_tokens(k) for k in kws):
                return {**it, "verified_by": "installed_keyword"}
            if _tagged_other_brand(kws):
                continue
            if b_low in pt and it["document_id"] not in seen_ids:
                seen_ids.add(it["document_id"])
                cand_direct.append(it)
            elif any(w in pt for w in ("logo", "brand", "ai", "app", "vpn", "tech", "sub", "store")):
                if it["document_id"] not in seen_ids:
                    seen_ids.add(it["document_id"])
                    cand_generic_installed.append(it)

        # 2. Search Telegram public custom emoji sticker sets by exact brand name
        for search_q in (b_low, f"{b_low} logo"):
            try:
                found_sets = await client(
                    functions.messages.SearchEmojiStickerSetsRequest(
                        q=search_q,
                        hash=0,
                        exclude_featured=False,
                    )
                )
                for s_cov in (getattr(found_sets, "sets", []) or [])[:4]:
                    s_obj = getattr(s_cov, "set", s_cov)
                    s_id = getattr(s_obj, "id", None)
                    s_hash = getattr(s_obj, "access_hash", None)
                    if not s_id or s_hash is None:
                        continue
                    try:
                        full_set = await client(
                            functions.messages.GetStickerSetRequest(
                                stickerset=types.InputStickerSetID(id=s_id, access_hash=s_hash),
                                hash=0,
                            )
                        )
                        entries = self._extract_set_entries(full_set)
                        for it in entries:
                            kws = [str(k).lower() for k in (it.get("keywords") or [])]
                            if any(b_low in extract_brand_tokens(k) for k in kws):
                                return {**it, "verified_by": "telegram_search_keyword"}
                            if _tagged_other_brand(kws):
                                continue
                            if it["document_id"] not in seen_ids:
                                seen_ids.add(it["document_id"])
                                cand_search.append(it)
                    except Exception:
                        continue
            except Exception as exc:
                logger.debug("SearchEmojiStickerSetsRequest(%s) err: %s", search_q, exc)

        cand_entries = cand_direct + cand_search + cand_generic_installed
        if not cand_entries or ai_client is None:
            return None

        # 3. Download raster image thumbnails (image/webp, png, or PhotoSize thumb) and match visually via Gemini Vision
        vision_cands: list[dict[str, Any]] = []
        for it in cand_entries[:12]:
            doc = it.get("doc")
            if doc is None:
                continue
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            raw_b: Optional[bytes] = None
            try:
                if mime in ("image/webp", "image/png", "image/jpeg"):
                    dl = await client.download_media(doc, bytes)
                    if isinstance(dl, (bytes, bytearray)):
                        raw_b = bytes(dl)
                else:
                    # Prefer static PhotoSize thumbnail if animated tgs/webm
                    thumbs = getattr(doc, "thumbs", None) or []
                    raster_thumb = next(
                        (t for t in thumbs if type(t).__name__ in ("PhotoSize", "PhotoSizeProgressive")),
                        None,
                    )
                    if raster_thumb is not None:
                        dl = await client.download_media(doc, bytes, thumb=raster_thumb)
                        if isinstance(dl, (bytes, bytearray)):
                            raw_b = bytes(dl)
            except Exception:
                raw_b = None
            img_b, img_m = _pick_image_bytes_and_mime(doc, raw_b or b"")
            if img_b and img_m:
                vision_cands.append({**it, "image_bytes": img_b, "image_mime": img_m})
            if len(vision_cands) >= 10:
                break

        if not vision_cands:
            return None

        matches = await _vision_match_brand_logos(ai_client, [b_low], vision_cands)
        if matches:
            return {**matches[0], "verified_by": "telegram_vision"}
        return None
