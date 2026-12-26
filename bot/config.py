import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _int_list(value: str) -> set[int]:
    return {int(x) for x in value.replace(" ", "").split(",") if x}


@dataclass(frozen=True)
class Config:
    bot_token: str
    storage_chat_id: int | None
    allowed_users: set[int]
    admin_ids: set[int]
    cookies_file: Path
    data_dir: Path
    max_file_mb: int
    max_parallel: int


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN не задан (см. .env.example)")

    storage = os.getenv("STORAGE_CHAT_ID", "").strip()
    cookies = os.getenv("COOKIES_FILE", "").strip()
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)

    return Config(
        bot_token=token,
        storage_chat_id=int(storage) if storage else None,
        allowed_users=_int_list(os.getenv("ALLOWED_USERS", "")),
        admin_ids=_int_list(os.getenv("ADMIN_IDS", "")),
        # Файл может появиться позже (загрузка через бота) — проверяется при каждом скачивании
        cookies_file=Path(cookies) if cookies else data_dir / "cookies.txt",
        data_dir=data_dir,
        max_file_mb=int(os.getenv("MAX_FILE_MB", "50")),
        max_parallel=int(os.getenv("MAX_PARALLEL", "3")),
    )
