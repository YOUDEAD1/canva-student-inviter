from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from .admin_bot import AdminBot
from .ai_client import AIClient
from .config import ConfigError, load_config
from .storage import SupportStorage
from .store_adapter import StoreAdapter
from .worker_runner import MongoWorkerRunner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _handle_health(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        await asyncio.wait_for(reader.read(1024), timeout=2.0)
        body = b'{"status":"ok"}'
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + body
        )
        writer.write(response)
        await writer.drain()
    except Exception:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _start_health_server() -> asyncio.AbstractServer:
    port_raw = os.getenv("PORT", "10000").strip()
    port = int(port_raw) if port_raw.isdigit() else 10000
    server = await asyncio.start_server(_handle_health, "0.0.0.0", port)
    logger.info("Health HTTP server listening on 0.0.0.0:%s", port)
    return server


async def _run() -> None:
    config = load_config()
    storage = SupportStorage(
        config.db_path,
        config.session_encryption_key,
        mongo_uri=config.mongo_uri,
        mongo_db_name=config.mongo_db_name,
    )
    store_adapter = StoreAdapter(
        mode=config.store_db_mode,
        api_url=config.store_api_url,
        api_key=config.store_api_key,
        mongo_uri=config.mongo_uri,
        mongo_db_name=config.mongo_db_name,
    )
    ai_client = AIClient(
        provider=config.ai_provider,
        api_keys=config.ai_api_keys,
        base_url=config.ai_base_url,
        model=config.ai_model,
        knowledge_file=config.knowledge_file,
        store_docs_dir=config.store_docs_dir,
        store_adapter=store_adapter,
        language=config.bot_language,
    )
    worker_only = os.getenv("WORKER_ONLY", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    runner = (
        MongoWorkerRunner(config=config, storage=storage, ai_client=ai_client)
        if worker_only and config.mongo_uri
        else AdminBot(config=config, storage=storage, ai_client=ai_client)
    )
    enable_health = os.getenv("ENABLE_HEALTH_SERVER", "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    health_server = await _start_health_server() if enable_health else None
    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()

    def _on_shutdown_signal(sig_name: str) -> None:
        logger.info("Received %s; stopping runner and disconnecting Telethon cleanly...", sig_name)
        for s_name in ("SIGTERM", "SIGINT"):
            sig_obj = getattr(signal, s_name, None)
            if sig_obj is not None:
                try:
                    loop.remove_signal_handler(sig_obj)
                except Exception:
                    pass
        req_stop = getattr(runner, "request_stop", None)
        if callable(req_stop):
            req_stop()
        if current_task is not None and not current_task.done():
            current_task.cancel()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is None:
            continue
        try:
            loop.add_signal_handler(sig_obj, _on_shutdown_signal, sig_name)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        try:
            await runner.start()
        except asyncio.CancelledError:
            logger.info("Runner cancelled for clean shutdown")
    finally:
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        await runner.stop()
        await ai_client.close()
        await store_adapter.close()
        storage.close()


def main() -> int:
    try:
        asyncio.run(_run())
    except ConfigError as exc:
        logging.error("Configuration error: %s", exc)
        return 1
    except KeyboardInterrupt:
        logging.info("Stopped by user")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
