"""Telegram Premium custom-emoji catalog, live pack lookup, Vision logo matching, and message entity rendering."""
from __future__ import annotations

import asyncio
import base64
import copy
import html as _html_mod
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
    ultra add amily verify verified verifying verifying card cards need free link links member members test tests
    core unlimited starter individual high fresh device devices invite invites pack packs promo customer
    essential flow build back call camera factory fan scale pattern hobby advance gem stand wait video vip
    w24h h24 pix upi pixpay acc buisness bussiness rendar queue non warranty share shared people users user apps
    all working month_1 day_1 months days years business
    """.split()
)

_UNAMBIGUOUS_PROSE_BRANDS = frozenset(
    """
    chatgpt openai claude anthropic gemini grok deepseek kimi canva capcut netflix spotify youtube
    nordvpn expressvpn surfshark pandavpn hotspotshield proton protonvpn manus replit lovable cursor
    elevenlabs autodesk figma notion discord crunchyroll shahid hotmail outlook coursera udemy
    eleven labs google ai
    """.split()
)

_EMOJI_STOP_FILTER = _EMOJI_STOP - {"canva", "capcut", "chatgpt", "openai"}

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
        if t not in _EMOJI_STOP_FILTER and not re.fullmatch(r"\d+[a-z]{0,3}", t) and (len(t) >= 3 or t == "x"):
            if t not in out:
                out.append(t)
    return out


def _is_verified_emoji_doc(doc: dict[str, Any]) -> bool:
    if doc.get("visual_ok") is False or doc.get("visual_rejected"):
        return False
    return str(doc.get("verified_by") or "") in {
        "store_template",
        "telegram_vision",
        "owner",
        "store_product",
    }


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


_FENCE_CODE_RE = re.compile(r"```(?:([A-Za-z0-9_+-]+)\r?\n)?([\s\S]*?)```")
_HTML_INLINE_TAG_ALT = (
    r"<(?P<htag>pre|code|b|strong|i|em|u|s)>\s*(?P<hbody>[\s\S]*?)\s*</(?P=htag)>"
    r"|<a\s+href=[\"'](?P<aurl>https?://[^\"'\s>]+)[\"'][^>]*>(?P<abody>[^<]+)</a>"
)
_INLINE_MD_RE = re.compile(
    r"`(?P<code_txt>[^`\r\n]+)`"
    r"|(?P<html_wrap>" + _HTML_INLINE_TAG_ALT + r")"
    r"|\[(?P<lnk_lbl>[^\[\]\r\n]+?)\]\((?P<lnk_url>https?://[^\s<>()]+(?:\([^\s<>()]*\)[^\s<>()]*)*)\)"
    r"|^[ \t]{0,3}#{1,6}[ \t]+(?P<hdr_txt>[^\r\n]+)$"
    r"|\*\*(?P<bold_txt>[^*\r\n]+?)\*\*"
    r"|~~(?P<strike_txt>[^~\r\n]+?)~~"
    r"|\|\|(?P<spoil_txt>[^|\r\n]+?)\|\|"
    r"|(?<![\w*\\])\*(?P<ital_txt>[^*\r\n\s](?:[^*\r\n]*?[^*\r\n\s])?)\*(?![\w*])",
    flags=re.MULTILINE,
)


def parse_telegram_markdown(text: str) -> tuple[str, list[types.TypeMessageEntity]]:
    """Convert LLM Markdown/safe-HTML formatting into plain Telegram text + exact UTF-16 MessageEntities.

    Leaves email/password tokens, snake_case identifiers, and math expressions intact while cleanly
    stripping **bold**, `code`, ```pre```, [label](url), ### headings, ~~strike~~, ||spoiler||, and * bullets.
    """
    raw = str(text or "")
    if not raw:
        return "", []

    out_parts: list[str] = []
    out_entities: list[types.TypeMessageEntity] = []
    u16_cur = 0

    def _emit_plain(s: str) -> None:
        nonlocal u16_cur
        if not s:
            return
        out_parts.append(s)
        u16_cur += utf16_len(s)

    def _parse_inline(seg: str) -> None:
        nonlocal u16_cur
        pos = 0
        for m in _INLINE_MD_RE.finditer(seg):
            if m.start() < pos:
                continue
            if m.start() > pos:
                _emit_plain(seg[pos : m.start()])

            g = m.groupdict()
            if g.get("code_txt") is not None:
                body = g["code_txt"]
                ent_st = u16_cur
                _emit_plain(body)
                if u16_cur > ent_st:
                    out_entities.append(types.MessageEntityCode(offset=ent_st, length=u16_cur - ent_st))
            elif g.get("html_wrap") is not None:
                if g.get("aurl") is not None:
                    url = g["aurl"]
                    lbl = _html_mod.unescape(g.get("abody") or "")
                    if lbl.strip().rstrip("/") == url.strip().rstrip("/"):
                        _emit_plain(url)
                    else:
                        ent_st = u16_cur
                        _emit_plain(lbl)
                        if u16_cur > ent_st:
                            out_entities.append(types.MessageEntityTextUrl(offset=ent_st, length=u16_cur - ent_st, url=url))
                else:
                    tag = (g.get("htag") or "").lower()
                    inner = g.get("hbody") or ""
                    ent_st = u16_cur
                    if tag in ("code", "pre"):
                        _emit_plain(_html_mod.unescape(inner))
                        if u16_cur > ent_st:
                            cls = types.MessageEntityPre if tag == "pre" else types.MessageEntityCode
                            kw = {"language": ""} if tag == "pre" else {}
                            out_entities.append(cls(offset=ent_st, length=u16_cur - ent_st, **kw))
                    else:
                        _parse_inline(inner)
                        if u16_cur > ent_st:
                            cls_map = {
                                "b": types.MessageEntityBold,
                                "strong": types.MessageEntityBold,
                                "i": types.MessageEntityItalic,
                                "em": types.MessageEntityItalic,
                                "u": types.MessageEntityUnderline,
                                "s": types.MessageEntityStrike,
                            }
                            out_entities.append(cls_map[tag](offset=ent_st, length=u16_cur - ent_st))
            elif g.get("lnk_url") is not None:
                url = g["lnk_url"]
                lbl = g.get("lnk_lbl") or ""
                if lbl.strip().rstrip("/") == url.strip().rstrip("/"):
                    _emit_plain(url)
                else:
                    ent_st = u16_cur
                    _parse_inline(lbl)
                    if u16_cur > ent_st:
                        out_entities.append(types.MessageEntityTextUrl(offset=ent_st, length=u16_cur - ent_st, url=url))
            elif g.get("hdr_txt") is not None:
                ent_st = u16_cur
                _parse_inline(g["hdr_txt"])
                if u16_cur > ent_st:
                    out_entities.append(types.MessageEntityBold(offset=ent_st, length=u16_cur - ent_st))
            elif g.get("bold_txt") is not None:
                body = g["bold_txt"]
                # Avoid overlapping Bold on pure inline code (`...`) — keep crisp monospace
                m_pure_code = re.fullmatch(r"`([^`\r\n]+)`", body.strip())
                ent_st = u16_cur
                if m_pure_code:
                    _emit_plain(m_pure_code.group(1))
                    if u16_cur > ent_st:
                        out_entities.append(types.MessageEntityCode(offset=ent_st, length=u16_cur - ent_st))
                else:
                    _parse_inline(body)
                    if u16_cur > ent_st:
                        out_entities.append(types.MessageEntityBold(offset=ent_st, length=u16_cur - ent_st))
            elif g.get("strike_txt") is not None:
                ent_st = u16_cur
                _parse_inline(g["strike_txt"])
                if u16_cur > ent_st:
                    out_entities.append(types.MessageEntityStrike(offset=ent_st, length=u16_cur - ent_st))
            elif g.get("spoil_txt") is not None:
                ent_st = u16_cur
                _parse_inline(g["spoil_txt"])
                if u16_cur > ent_st:
                    out_entities.append(types.MessageEntitySpoiler(offset=ent_st, length=u16_cur - ent_st))
            elif g.get("ital_txt") is not None:
                ent_st = u16_cur
                _parse_inline(g["ital_txt"])
                if u16_cur > ent_st:
                    out_entities.append(types.MessageEntityItalic(offset=ent_st, length=u16_cur - ent_st))
            pos = m.end()

        if pos < len(seg):
            _emit_plain(seg[pos:])

    fence_pos = 0
    for fm in _FENCE_CODE_RE.finditer(raw):
        if fm.start() > fence_pos:
            prose = re.sub(r"(?m)^([ \t]*)\*[ \t]+", r"\1• ", raw[fence_pos : fm.start()])
            _parse_inline(prose)
        lang = str(fm.group(1) or "").strip()
        code_body = str(fm.group(2) or "").strip("\r\n")
        if code_body:
            ent_st = u16_cur
            _emit_plain(code_body)
            out_entities.append(types.MessageEntityPre(offset=ent_st, length=u16_cur - ent_st, language=lang))
        fence_pos = fm.end()

    if fence_pos < len(raw):
        prose = re.sub(r"(?m)^([ \t]*)\*[ \t]+", r"\1• ", raw[fence_pos:])
        _parse_inline(prose)

    out_entities.sort(key=lambda e: (int(e.offset), int(e.length)))
    return "".join(out_parts), out_entities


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
            toks = extract_brand_tokens(nm)
            if toks:
                tok = toks[0]
                brand_votes.setdefault(tok, {})
                brand_votes[tok][eid] = brand_votes[tok].get(eid, 0) + weight
    except Exception as exc:
        logger.debug("Product emoji scan error: %s", exc)

    # 3. Cached verified emojis ONLY from ai_custom_emojis (UI + Brand)
    try:
        for doc in db["ai_custom_emojis"].find({}):
            eid_s = str(doc.get("custom_emoji_id") or "").strip()
            if not eid_s.isdigit():
                continue
            if doc.get("visual_ok") is False or doc.get("visual_rejected"):
                continue
            eid = int(eid_s)
            kind = str(doc.get("kind") or "")
            alt_c = normalize_unicode_emoji(str(doc.get("alt") or ""))
            weight = int(doc.get("priority") or 4)
            v_by = str(doc.get("verified_by") or "")
            if kind == "ui" and alt_c:
                if v_by in {"store_template", "telegram_vision", "owner"} or doc.get("visual_ok") is True:
                    ui_votes.setdefault(alt_c, {})
                    ui_votes[alt_c][eid] = ui_votes[alt_c].get(eid, 0) + weight
            elif kind == "brand":
                if v_by and v_by not in {"telegram_vision", "owner", "store_product"} and doc.get("visual_ok") is not True:
                    continue
                for bk in doc.get("brand_keys") or []:
                    b_raw = str(bk).lower().strip()
                    b_norm = _EMOJI_ALIAS.get(b_raw, b_raw)
                    if b_norm and b_norm not in _EMOJI_STOP_FILTER:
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


def _split_protected_segments(
    raw: str,
    base_entities: Optional[Sequence[types.TypeMessageEntity]] = None,
) -> list[tuple[str, bool]]:
    """Split text into alternating (segment, is_protected) chunks covering regex spans and code/link entities."""
    spans: list[tuple[int, int]] = [m.span() for m in _PROTECTED_SPAN_RE.finditer(raw)]

    if base_entities:
        u16_to_py: list[int] = [0]
        for py_idx, ch in enumerate(raw):
            step = 2 if ord(ch) > 0xFFFF else 1
            for _ in range(step):
                u16_to_py.append(py_idx + 1)
        max_u16 = len(u16_to_py) - 1
        for ent in base_entities:
            if isinstance(
                ent,
                (
                    types.MessageEntityCode,
                    types.MessageEntityPre,
                    types.MessageEntityTextUrl,
                    types.MessageEntityUrl,
                    types.MessageEntityEmail,
                    types.MessageEntityCustomEmoji,
                ),
            ):
                st_u = max(0, min(int(ent.offset), max_u16))
                en_u = max(st_u, min(int(ent.offset) + int(ent.length), max_u16))
                if en_u > st_u:
                    spans.append((u16_to_py[st_u], u16_to_py[en_u]))

    if not spans:
        return [(raw, False)]

    spans.sort(key=lambda s: (s[0], s[1]))
    merged: list[tuple[int, int]] = []
    for st, en in spans:
        if en <= st:
            continue
        if merged and st <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], en))
        else:
            merged.append((st, en))

    segs: list[tuple[str, bool]] = []
    cur = 0
    for st, en in merged:
        if st > cur:
            segs.append((raw[cur:st], False))
        segs.append((raw[st:en], True))
        cur = en
    if cur < len(raw):
        segs.append((raw[cur:], False))
    return segs


def apply_premium_emoji_entities(
    text: str,
    ui_map: dict[str, int],
    brand_map: dict[str, int],
    *,
    allow_brand_prefix: bool = True,
    max_entities: int = 8,
    max_brand_prefixes: int = 2,
    base_entities: Optional[Sequence[types.TypeMessageEntity]] = None,
) -> tuple[str, Optional[list[types.TypeMessageEntity]]]:
    """Attach verified Telegram Premium MessageEntityCustomEmoji entities while preserving Markdown/base entities."""
    raw = str(text or "")
    base_list = [copy.copy(e) for e in (base_entities or []) if getattr(e, "length", 0) > 0]
    if not raw or (not ui_map and not brand_map):
        return raw, (base_list or None)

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

    segs = _split_protected_segments(raw, base_entities=base_list)
    out_chunks: list[str] = []
    entities: list[types.TypeMessageEntity] = []
    running_u16 = 0
    running_orig_u16 = 0
    insertions: list[tuple[int, int]] = []
    brand_used: set[str] = set()
    brand_inserted = 0

    sparkle_char = "✨"

    for seg, is_protected in segs:
        if not seg:
            continue
        if is_protected:
            seg_u16 = utf16_len(seg)
            out_chunks.append(seg)
            running_u16 += seg_u16
            running_orig_u16 += seg_u16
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
                word_raw = bm.group(1)
                word_low = word_raw.lower().strip("_-")
                if word_low in _EMOJI_STOP_FILTER:
                    continue
                norm_brand = _EMOJI_ALIAS.get(word_low, word_low)
                if norm_brand in _EMOJI_STOP_FILTER:
                    continue
                is_unambiguous = (norm_brand in _UNAMBIGUOUS_PROSE_BRANDS) or (word_raw[:1].isupper() and len(word_low) >= 4)
                if not is_unambiguous:
                    continue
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
                gap_u16 = utf16_len(gap)
                out_chunks.append(gap)
                running_u16 += gap_u16
                running_orig_u16 += gap_u16
            if kind == "ui":
                matched_txt = seg[st:en]
                u_len = utf16_len(matched_txt)
                out_chunks.append(matched_txt)
                entities.append(types.MessageEntityCustomEmoji(offset=running_u16, length=u_len, document_id=int(doc_id)))
                running_u16 += u_len
                running_orig_u16 += u_len
                pos = en
            else:
                if brand_inserted >= max_brand_prefixes:
                    pos = st
                    continue
                prefix_tok = f"{sparkle_char} "
                char_len = utf16_len(sparkle_char)
                tok_len = utf16_len(prefix_tok)
                out_chunks.append(prefix_tok)
                entities.append(types.MessageEntityCustomEmoji(offset=running_u16, length=char_len, document_id=int(doc_id)))
                insertions.append((running_orig_u16, tok_len))
                running_u16 += tok_len
                brand_inserted += 1
                pos = st

        if pos < len(seg):
            tail = seg[pos:]
            tail_u16 = utf16_len(tail)
            out_chunks.append(tail)
            running_u16 += tail_u16
            running_orig_u16 += tail_u16

    def _map_u16(pos_u16: int) -> int:
        return pos_u16 + sum(ins_len for ins_pos, ins_len in insertions if ins_pos <= pos_u16)

    shifted_base: list[types.TypeMessageEntity] = []
    for be in base_list:
        new_off = _map_u16(int(be.offset))
        new_end = _map_u16(int(be.offset) + int(be.length))
        new_len = new_end - new_off
        if new_len > 0:
            be.offset = new_off
            be.length = new_len
            shifted_base.append(be)

    if not entities and not shifted_base:
        return raw, None
    merged = sorted(shifted_base + entities, key=lambda e: (int(e.offset), int(e.length)))
    return ("".join(out_chunks) if out_chunks else raw), merged


def collect_emoji_candidates(
    text: str,
    ui_map: dict[str, int],
    brand_map: dict[str, int],
    *,
    allow_brand_prefix: bool = True,
    base_entities: Optional[Sequence[types.TypeMessageEntity]] = None,
) -> tuple[dict[str, int], dict[str, int], list[dict[str, Any]]]:
    """Identify exact (doc_id, kind, label, snippet) custom emojis that apply_premium_emoji_entities would emit."""
    rendered, ents = apply_premium_emoji_entities(
        text,
        ui_map,
        brand_map,
        allow_brand_prefix=allow_brand_prefix,
        base_entities=base_entities,
    )
    if not ents:
        return {}, {}, []

    used_ui: dict[str, int] = {}
    used_brands: dict[str, int] = {}
    specs: list[dict[str, Any]] = []
    id_to_ui = {int(v): k for k, v in ui_map.items()}
    id_to_brand = {int(v): k for k, v in brand_map.items()}

    u16_to_py: list[int] = [0]
    for py_idx, ch in enumerate(rendered):
        step = 2 if ord(ch) > 0xFFFF else 1
        for _ in range(step):
            u16_to_py.append(py_idx + 1)

    for ent in ents:
        if not isinstance(ent, types.MessageEntityCustomEmoji):
            continue
        did = int(ent.document_id)
        p_st = u16_to_py[min(ent.offset, len(u16_to_py) - 1)]
        p_en = u16_to_py[min(ent.offset + ent.length, len(u16_to_py) - 1)]
        token = rendered[p_st:p_en]
        norm_tok = normalize_unicode_emoji(token)
        ctx = rendered[max(0, p_st - 45) : min(len(rendered), p_en + 55)].strip()
        if norm_tok in ui_map and int(ui_map[norm_tok]) == did:
            used_ui[norm_tok] = did
            specs.append({"doc_id": did, "kind": "ui", "label": norm_tok, "context": ctx})
        elif did in id_to_brand:
            following = rendered[p_en : min(len(rendered), p_en + 32)].lstrip()
            m_w = _BRAND_WORD_RE.match(following)
            b_lbl = _EMOJI_ALIAS.get((m_w.group(1).lower() if m_w else ""), (m_w.group(1).lower() if m_w else id_to_brand[did]))
            if b_lbl not in brand_map:
                b_lbl = id_to_brand[did]
            used_brands[b_lbl] = did
            specs.append({"doc_id": did, "kind": "brand", "label": b_lbl, "context": ctx})
        elif did in id_to_ui:
            lbl = id_to_ui[did]
            used_ui[lbl] = did
            specs.append({"doc_id": did, "kind": "ui", "label": lbl, "context": ctx})

    return used_ui, used_brands, specs


async def _download_custom_emoji_image(client: Any, doc_id: int) -> tuple[Optional[bytes], str, bool]:
    """Fetch a Telegram custom emoji document and download its raster image/thumbnail."""
    try:
        docs = await client(functions.messages.GetCustomEmojiDocumentsRequest(document_id=[int(doc_id)]))
        doc = docs[0] if isinstance(docs, list) and docs else None
        if doc is None:
            return None, "", False
        mime = str(getattr(doc, "mime_type", "") or "").lower()
        raw_b: Optional[bytes] = None
        if mime in ("image/webp", "image/png", "image/jpeg"):
            dl = await client.download_media(doc, bytes)
            if isinstance(dl, (bytes, bytearray)):
                raw_b = bytes(dl)
        else:
            thumbs = getattr(doc, "thumbs", None) or []
            raster_thumb = next(
                (t for t in thumbs if type(t).__name__ in ("PhotoSize", "PhotoSizeProgressive")),
                None,
            )
            if raster_thumb is not None:
                dl = await client.download_media(doc, bytes, thumb=raster_thumb)
                if isinstance(dl, (bytes, bytearray)):
                    raw_b = bytes(dl)
            else:
                return None, "", True
        img_b, img_m = _pick_image_bytes_and_mime(doc, raw_b or b"")
        return img_b, img_m, (not img_b)
    except Exception as exc:
        logger.debug("GetCustomEmojiDocumentsRequest(%s) err: %s", doc_id, exc)
        return None, "", False


async def _vision_verify_emoji_candidate(
    ai_client: Any,
    img_bytes: bytes,
    img_mime: str,
    *,
    kind: str,
    label: str,
    context: str,
) -> tuple[bool, bool, str]:
    """Inspect the rendered custom emoji artwork + sentence context with Gemini Vision before sending."""
    if ai_client is None or getattr(ai_client, "_provider", "") != "gemini":
        return False, False, ""
    if not getattr(ai_client, "_api_keys", None):
        return False, False, ""
    try:
        prompt = (
            "You visually inspect a Telegram Premium custom emoji BEFORE a support message is sent to a customer.\n"
            f"1) Candidate kind: {kind}\n"
            f"2) Intended symbol/brand: {label!r}\n"
            f"3) Exact message snippet where it will appear: {context!r}\n\n"
            "Look carefully at the image and answer STRICTLY with JSON:\n"
            '{"visual_desc": "<5-10 words describing the artwork>", "matches_visual": true|false, "fits_context": true|false}\n'
            "- Set matches_visual=false if the artwork is a random unrelated icon, meme, different logo, crypto coin, text badge, or does NOT clearly depict the intended symbol/brand.\n"
            "- Set fits_context=false if inserting this icon here looks unnatural, off-topic, or random (e.g., an AI/product brand logo placed beside an ordinary verb like 'verify deposit')."
        )
        raw_parts = await ai_client._gemini_contents_call(
            "You are a strict visual QA gate preventing random or mismatched Telegram custom emojis. Output raw JSON only.",
            [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": img_mime, "data": base64.b64encode(img_bytes).decode("ascii")}},
                    ],
                }
            ],
            tools=None,
            model_override="gemini-3.1-flash-lite",
            temperature=0.0,
        )
        raw_txt = "".join(str(p.get("text") or "") for p in raw_parts if isinstance(p, dict) and p.get("text"))
        m = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
        if not m:
            return False, False, ""
        parsed = json.loads(m.group(0))
        vis_ok = bool(parsed.get("matches_visual"))
        ctx_ok = bool(parsed.get("fits_context"))
        desc = str(parsed.get("visual_desc") or "")[:120]
        return vis_ok, ctx_ok, desc
    except Exception as exc:
        logger.debug("Pre-send emoji visual check skipped/failed (%s): %s", label, exc)
        return False, False, ""


async def _vision_verify_emoji_context_only(
    ai_client: Any,
    *,
    visual_desc: str,
    kind: str,
    label: str,
    context: str,
) -> bool:
    """Verify using cached visual description that placing this brand logo fits the target sentence naturally."""
    if ai_client is None or getattr(ai_client, "_provider", "") != "gemini":
        return False
    if not getattr(ai_client, "_api_keys", None):
        return False
    try:
        prompt = (
            f"Custom emoji visual artwork: {visual_desc!r} (brand={label!r}, kind={kind}).\n"
            f"Message snippet: {context!r}\n"
            'Does placing this brand logo right before this word make clear sense? Reply JSON only: {"fits_context": true|false}'
        )
        raw_parts = await ai_client._gemini_contents_call(
            "Output JSON only.",
            [{"role": "user", "parts": [{"text": prompt}]}],
            tools=None,
            model_override="gemini-3.1-flash-lite",
            temperature=0.0,
        )
        raw_txt = "".join(str(p.get("text") or "") for p in raw_parts if isinstance(p, dict) and p.get("text"))
        m = re.search(r"\{.*\}", raw_txt, flags=re.DOTALL)
        return bool(m and json.loads(m.group(0)).get("fits_context"))
    except Exception:
        return False


async def verify_and_apply_premium_emojis(
    client: Any,
    ai_client: Any,
    text: str,
    ui_map: dict[str, int],
    brand_map: dict[str, int],
    *,
    db: Any = None,
    visual_cache: Optional[dict[tuple[int, str], dict[str, Any]]] = None,
    allow_brand_prefix: bool = True,
    base_entities: Optional[Sequence[types.TypeMessageEntity]] = None,
) -> tuple[str, Optional[list[types.TypeMessageEntity]]]:
    """Inspect proposed custom emojis visually via Gemini Vision before attaching them to an outgoing message."""
    base_list = [copy.copy(e) for e in (base_entities or []) if getattr(e, "length", 0) > 0]
    used_ui, used_brands, specs = collect_emoji_candidates(
        text,
        ui_map,
        brand_map,
        allow_brand_prefix=allow_brand_prefix,
        base_entities=base_list,
    )
    if not specs or client is None:
        return str(text or ""), (base_list or None)

    cache = visual_cache if visual_cache is not None else {}
    approved_ui: dict[str, int] = {}
    approved_brands: dict[str, int] = {}

    for spec in specs:
        did = int(spec["doc_id"])
        kind = str(spec["kind"])
        lbl = str(spec["label"])
        ctx = str(spec["context"])
        ck = (did, f"{kind}:{lbl}")
        entry = cache.get(ck)

        if entry is None and db is not None:
            doc_id_key = f"ui:{lbl}" if kind == "ui" else f"brand:{lbl}"
            try:
                db_doc = await asyncio.to_thread(
                    lambda k=doc_id_key: db["ai_custom_emojis"].find_one({"_id": k})
                )
                if isinstance(db_doc, dict) and str(db_doc.get("custom_emoji_id") or "") == str(did):
                    if db_doc.get("visual_ok") is False or db_doc.get("visual_rejected"):
                        entry = {"visual_ok": False, "desc": str(db_doc.get("visual_note") or "")}
                        cache[ck] = entry
                    elif db_doc.get("visual_ok") is True and db_doc.get("visual_verified_label") == lbl:
                        entry = {
                            "visual_ok": True,
                            "desc": str(db_doc.get("visual_note") or lbl),
                            "verified_by": str(db_doc.get("verified_by") or ""),
                        }
                        cache[ck] = entry
                    elif str(db_doc.get("verified_by") or "") == "store_template":
                        entry = {"store_template_pending": True, "verified_by": "store_template"}
            except Exception:
                pass

        visual_ok = False
        ctx_ok = False

        if entry is not None and entry.get("visual_ok") is False:
            continue
        elif entry is not None and entry.get("visual_ok") is True:
            visual_ok = True
            if kind == "ui":
                ctx_ok = True
            else:
                ctx_ok = await _vision_verify_emoji_context_only(
                    ai_client,
                    visual_desc=str(entry.get("desc") or lbl),
                    kind=kind,
                    label=lbl,
                    context=ctx,
                )
        else:
            img_b, img_m, is_vec_no_thumb = await _download_custom_emoji_image(client, did)
            if img_b and img_m:
                vis_res, c_res, desc = await _vision_verify_emoji_candidate(
                    ai_client,
                    img_b,
                    img_m,
                    kind=kind,
                    label=lbl,
                    context=ctx,
                )
                visual_ok = vis_res
                ctx_ok = c_res
                cache[ck] = {"visual_ok": vis_res, "desc": desc}
                if db is not None:
                    doc_id_key = f"ui:{lbl}" if kind == "ui" else f"brand:{lbl}"
                    try:
                        if vis_res:
                            await asyncio.to_thread(
                                lambda k=doc_id_key, d=str(did), lb=lbl, ds=desc: db["ai_custom_emojis"].update_one(
                                    {"_id": k, "custom_emoji_id": d},
                                    {"$set": {"visual_ok": True, "visual_rejected": False, "visual_verified_label": lb, "visual_note": ds}},
                                )
                            )
                        else:
                            await asyncio.to_thread(
                                lambda k=doc_id_key, d=str(did): db["ai_custom_emojis"].delete_one(
                                    {"_id": k, "custom_emoji_id": d}
                                )
                            )
                    except Exception:
                        pass
            elif is_vec_no_thumb and kind == "ui" and (entry or {}).get("verified_by") == "store_template":
                visual_ok = True
                ctx_ok = True
                cache[ck] = {"visual_ok": True, "desc": f"store_template:{lbl}"}
            else:
                cache[ck] = {"visual_ok": False, "desc": "unverifiable_media"}

        if visual_ok and ctx_ok:
            if kind == "ui" and lbl in used_ui:
                approved_ui[lbl] = used_ui[lbl]
            elif kind == "brand" and lbl in used_brands:
                approved_brands[lbl] = used_brands[lbl]

    if not approved_ui and not approved_brands:
        return str(text or ""), (base_list or None)
    return apply_premium_emoji_entities(
        text,
        approved_ui,
        approved_brands,
        allow_brand_prefix=bool(allow_brand_prefix and approved_brands),
        base_entities=base_list,
    )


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

        # 1. Seed curated UI (custom_texts/custom_buttons) & verified product brand emojis cleanly
        ui_map, brand_map = await asyncio.to_thread(build_emoji_catalog_from_db, db)
        now_iso = now.isoformat()
        store_ui_chars: set[str] = set()
        for col_name in ("custom_texts", "custom_buttons"):
            for doc in await asyncio.to_thread(lambda cn=col_name: list(db[cn].find({}))):
                txt = str(doc.get("text") or doc.get("value") or "")
                for _, ch_raw in re.findall(r'<tg-emoji\s+emoji-id="(\d+)"[^>]*>(.*?)</tg-emoji>', txt):
                    ch_c = normalize_unicode_emoji(re.sub(r"<[^>]+>", "", ch_raw))
                    if ch_c:
                        store_ui_chars.add(ch_c)

        for ch, doc_id in ui_map.items():
            upd_fields: dict[str, Any] = {"custom_emoji_id": str(doc_id), "kind": "ui", "alt": ch, "priority": 5, "updated_at": now_iso}
            if ch in store_ui_chars:
                upd_fields["verified_by"] = "store_template"
            await asyncio.to_thread(
                lambda c=ch, uf=upd_fields: db["ai_custom_emojis"].update_one(
                    {"_id": f"ui:{c}"},
                    {"$set": uf},
                    upsert=True,
                )
            )
        for bk, doc_id in brand_map.items():
            if bk in _EMOJI_STOP_FILTER:
                continue
            await asyncio.to_thread(
                lambda b=bk, d=doc_id: db["ai_custom_emojis"].update_one(
                    {"_id": f"brand:{b}"},
                    {"$set": {"custom_emoji_id": str(d), "kind": "brand", "brand_keys": [b], "priority": 5, "updated_at": now_iso}},
                    upsert=True,
                )
            )

        # 2. Fetch installed custom emoji packs strictly for visual Vision matching (NEVER blind scrape!)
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

        # First pass: apply any already-known PRIMARY brand match immediately
        updated_local = 0
        updated_ext = 0
        still_missing_brands: dict[str, str] = {}  # brand_tok -> representative product name
        matched_local_ids: set[Any] = set()
        matched_ext_ids: set[Any] = set()

        for p in missing_local:
            nm = str(p.get("name_en") or p.get("name_ar") or p.get("name") or "")
            toks = extract_brand_tokens(nm)
            if not toks:
                continue
            bt = toks[0]
            matched_id = brand_map.get(bt)
            if matched_id:
                await asyncio.to_thread(
                    lambda pid=p["_id"], eid=str(matched_id): db["products"].update_one(
                        {"_id": pid, "emoji_edited": {"$ne": True}},
                        {"$set": {"custom_emoji_id": eid, "custom_emoji_auto": True, "custom_emoji_fallback": False}},
                    )
                )
                matched_local_ids.add(p["_id"])
                updated_local += 1
            elif force or now >= self._brand_cooldown_until.get(bt, datetime.min.replace(tzinfo=timezone.utc)):
                still_missing_brands.setdefault(bt, nm)

        for ep in missing_ext:
            nm = str(ep.get("name") or "")
            toks = extract_brand_tokens(nm)
            if not toks:
                continue
            bt = toks[0]
            matched_id = brand_map.get(bt)
            if matched_id:
                await asyncio.to_thread(
                    lambda epid=ep["_id"], eid=str(matched_id): db["ext_products"].update_one(
                        {"_id": epid, "emoji_edited": {"$ne": True}},
                        {"$set": {"emoji_id": eid, "emoji_auto": True, "emoji_fallback": False}},
                    )
                )
                matched_ext_ids.add(ep["_id"])
                updated_ext += 1
            elif force or now >= self._brand_cooldown_until.get(bt, datetime.min.replace(tzinfo=timezone.utc)):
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

        # 1. Inspect candidates from @LARA_V2 installed packs + Telegram search, ALWAYS passing through Vision before trusting!
        for it in installed_items:
            pt = str(it.get("pack_title") or "").lower()
            kws = [str(k).lower() for k in (it.get("keywords") or [])]
            if _tagged_other_brand(kws):
                continue
            if any(b_low in extract_brand_tokens(k) for k in kws) or b_low in pt:
                if it["document_id"] not in seen_ids:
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
                            if _tagged_other_brand(kws):
                                continue
                            if it["document_id"] not in seen_ids:
                                seen_ids.add(it["document_id"])
                                if any(b_low in extract_brand_tokens(k) for k in kws):
                                    cand_direct.append(it)
                                else:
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
