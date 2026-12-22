from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv


# Official Telegram Desktop open-source client credentials used as fallback
# when TG_API_ID / TG_API_HASH are not explicitly provided.
DEFAULT_TG_API_ID = 2040
DEFAULT_TG_API_HASH = "b18441a1ff607e10a989891a5462e627"


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class AppConfig:
    tg_api_id: int
    tg_api_hash: str
    tg_bot_token: str
    admin_user_ids: frozenset[int]
    initial_support_session: str
    session_encryption_key: str
    ai_provider: str
    ai_api_keys: tuple[str, ...]
    ai_base_url: str
    ai_model: str
    bot_language: str
    debounce_seconds: float
    max_history_messages: int
    typing_delay_seconds: float
    auto_sync_history: bool
    sync_max_dialogs: int
    sync_messages_per_dialog: int
    knowledge_file: Path
    store_docs_dir: Path
    db_path: Path
    store_db_mode: str
    store_api_url: str
    store_api_key: str
    mongo_uri: str
    mongo_db_name: str


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _parse_int(name: str, raw: str) -> int:
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _parse_float(name: str, default: str, minimum: float = 0.0) -> float:
    raw = os.getenv(name, default).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be a float, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"Environment variable {name} must be >= {minimum}, got {value}")
    return value


def _parse_bool(name: str, default: str) -> bool:
    raw = os.getenv(name, default).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _parse_api_keys() -> tuple[str, ...]:
    raw_multi = os.getenv("AI_API_KEYS", "").strip()
    raw_single = os.getenv("AI_API_KEY", "").strip()
    keys: list[str] = []
    for source in (raw_multi, raw_single):
        if not source:
            continue
        for part in source.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in keys:
                keys.append(cleaned)
    if not keys:
        raise ConfigError("Missing required environment variable: AI_API_KEY (or AI_API_KEYS)")
    return tuple(keys)


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        ids.add(_parse_int("ADMIN_USER_IDS", cleaned))
    if not ids:
        raise ConfigError("ADMIN_USER_IDS must contain at least one numeric Telegram user ID")
    return frozenset(ids)


def load_config(env_path: str | Path | None = None) -> AppConfig:
    """Load and validate application configuration from environment variables."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    raw_api_id = os.getenv("TG_API_ID", "").strip()
    api_id = _parse_int("TG_API_ID", raw_api_id) if raw_api_id else DEFAULT_TG_API_ID
    if api_id <= 0:
        raise ConfigError("TG_API_ID must be a positive integer")

    api_hash = os.getenv("TG_API_HASH", "").strip() or DEFAULT_TG_API_HASH
    bot_token = _require_env("TG_BOT_TOKEN")
    admin_ids = _parse_admin_ids(_require_env("ADMIN_USER_IDS"))

    ai_provider = os.getenv("AI_PROVIDER", "openai_compatible").strip().lower()
    if ai_provider not in {"openai_compatible", "gemini"}:
        raise ConfigError("AI_PROVIDER must be 'openai_compatible' or 'gemini'")

    ai_api_keys = _parse_api_keys()
    ai_base_url = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    ai_model = os.getenv("AI_MODEL", "gpt-4o-mini").strip()
    if not ai_model:
        raise ConfigError("AI_MODEL cannot be empty")

    max_history = _parse_int("MAX_HISTORY_MESSAGES", os.getenv("MAX_HISTORY_MESSAGES", "12").strip())
    if max_history < 1 or max_history > 50:
        raise ConfigError("MAX_HISTORY_MESSAGES must be between 1 and 50")

    sync_max_dialogs = _parse_int("SYNC_MAX_DIALOGS", os.getenv("SYNC_MAX_DIALOGS", "120").strip())
    sync_messages_per_dialog = _parse_int(
        "SYNC_MESSAGES_PER_DIALOG", os.getenv("SYNC_MESSAGES_PER_DIALOG", "20").strip()
    )

    return AppConfig(
        tg_api_id=api_id,
        tg_api_hash=api_hash,
        tg_bot_token=bot_token,
        admin_user_ids=admin_ids,
        initial_support_session=os.getenv("TG_SUPPORT_SESSION", "").strip(),
        session_encryption_key=os.getenv("SESSION_ENCRYPTION_KEY", "").strip(),
        ai_provider=ai_provider,
        ai_api_keys=ai_api_keys,
        ai_base_url=ai_base_url,
        ai_model=ai_model,
        bot_language=os.getenv("BOT_LANGUAGE", "ar").strip() or "ar",
        debounce_seconds=_parse_float("DEBOUNCE_SECONDS", "1.2", minimum=0.0),
        max_history_messages=max_history,
        typing_delay_seconds=_parse_float("TYPING_DELAY_SECONDS", "0.4", minimum=0.0),
        auto_sync_history=_parse_bool("AUTO_SYNC_HISTORY", "true"),
        sync_max_dialogs=max(1, sync_max_dialogs),
        sync_messages_per_dialog=max(1, sync_messages_per_dialog),
        knowledge_file=Path(os.getenv("KNOWLEDGE_FILE", "data/store_knowledge.md").strip()),
        store_docs_dir=Path(os.getenv("STORE_DOCS_DIR", "data/store_docs").strip()),
        db_path=Path(os.getenv("DB_PATH", "data/support.db").strip()),
        store_db_mode=os.getenv("STORE_DB_MODE", "unconfigured").strip().lower(),
        store_api_url=os.getenv("STORE_API_URL", "").strip(),
        store_api_key=os.getenv("STORE_API_KEY", "").strip(),
        mongo_uri=os.getenv("MONGO_URI", "").strip(),
        mongo_db_name=os.getenv("MONGO_DB_NAME", "shop_db").strip() or "shop_db",
    )
