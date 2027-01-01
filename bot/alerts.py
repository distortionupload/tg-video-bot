"""Сообщения админу о том, что требует его внимания. Одна и та же беда — не чаще раза в EVERY секунд."""
import json
import logging
import os
import threading
import time
import urllib.request

log = logging.getLogger(__name__)
EVERY = 6 * 3600
ADMINS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]
_API = (os.getenv("TG_API_SERVER") or "https://api.telegram.org").rstrip("/")
_last: dict[str, float] = {}
_lock = threading.Lock()


def _post(text: str) -> None:
    for uid in ADMINS:
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"{_API}/bot{os.environ['BOT_TOKEN']}/sendMessage", json.dumps({"chat_id": uid, "text": text}).encode(),
                {"Content-Type": "application/json"}), timeout=15).close()
        except Exception as e:  # в тексте ошибки нет токена: пишем только её вид
            log.warning("alert to admin failed: %s %s", type(e).__name__, getattr(e, "code", ""))


def _send(text: str) -> None:
    threading.Thread(target=_post, args=(text,), daemon=True).start()


def alert(kind: str, text: str) -> None:
    with _lock:
        if time.time() - _last.get(kind, 0) < EVERY:
            return
        _last[kind] = time.time()
    log.warning("alert %s", kind)
    _send(text)


def clear(kind: str, text: str) -> None:
    """Беда прошла: сказать об этом, если о ней предупреждали."""
    with _lock:
        if not _last.pop(kind, None):
            return
    _send(text)
