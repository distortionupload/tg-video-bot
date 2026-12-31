"""Кэш: ссылка -> file_id в Telegram, чтобы не качать одно и то же дважды."""
import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo

from .downloader import (
    Downloaded, Downloader, MediaFile, cache_key, is_short, media_id, thumb_expired,
)

log = logging.getLogger(__name__)

TG_RETRIES = 3  # попыток загрузки файла в Telegram при сетевых сбоях


@dataclass
class Cached:
    # "video" | "animation" | "document" — один file_id;
    # "album" — JSON [{"t": "photo"|"video"|"audio", "id": file_id}, …];
    # "photos" — старый формат (JSON-список file_id фото), читается для совместимости
    file_id: str
    kind: str
    title: str
    url: str | None = None  # чистая ссылка на оригинал (без меток отправителя)
    ref: str | None = None  # короткий id записи для кнопок ◀ ▶ (callback_data ≤ 64 байт)
    thumb: str | None = None  # ссылка на обложку для строки inline-результата

    @property
    def is_album(self) -> bool:
        return self.kind in ("album", "photos")

    @property
    def album(self) -> list[tuple[str, str]]:
        """[(тип, file_id), …] фото и видео альбома (без музыки)."""
        if self.kind == "photos":
            return [("photo", i) for i in json.loads(self.file_id)]
        if self.kind == "album":
            return [(x["t"], x["id"]) for x in json.loads(self.file_id) if x["t"] != "audio"]
        return []

    @property
    def audio(self) -> str | None:
        """file_id музыки фото-поста."""
        if self.kind != "album":
            return None
        return next((x["id"] for x in json.loads(self.file_id) if x["t"] == "audio"), None)

    @property
    def is_rich(self) -> bool:
        """Нужно сообщение со слайдшоу и/или музыкой, а не просто фото или видео."""
        return self.is_album and (len(self.album) > 1 or self.audio is not None)


def make_ref(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:16]


class Cache:
    def __init__(self, db_path: Path):
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS media ("
            " key TEXT PRIMARY KEY, file_id TEXT NOT NULL, kind TEXT NOT NULL,"
            " title TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(media)")}
        if "url" not in cols:
            self.db.execute("ALTER TABLE media ADD COLUMN url TEXT")
        if "thumb" not in cols:
            self.db.execute("ALTER TABLE media ADD COLUMN thumb TEXT")
        self.db.execute("CREATE TABLE IF NOT EXISTS refs (ref TEXT PRIMARY KEY, key TEXT NOT NULL)")
        self.db.commit()

    def get(self, key: str) -> Cached | None:
        row = self.db.execute(
            "SELECT file_id, kind, title, url, thumb FROM media WHERE key = ?", (key,)
        ).fetchone()
        if not row:
            return None
        file_id, kind, title, url, thumb = row
        return Cached(file_id, kind, title, url, ref=make_ref(key), thumb=thumb)

    def get_by_ref(self, ref: str) -> Cached | None:
        row = self.db.execute("SELECT key FROM refs WHERE ref = ?", (ref,)).fetchone()
        return self.get(row[0]) if row else None

    def put(self, key: str, item: Cached) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO media (key, file_id, kind, title, url, thumb)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (key, item.file_id, item.kind, item.title, item.url, item.thumb),
        )
        self.db.execute("INSERT OR REPLACE INTO refs (ref, key) VALUES (?, ?)", (make_ref(key), key))
        self.db.commit()
        item.ref = item.ref or make_ref(key)


def _discard(task: asyncio.Task) -> None:
    """Результат ненужного скачивания — удалить файлы, когда оно закончится
    (поток yt-dlp прервать нельзя)."""
    def done(t: asyncio.Task):
        if not t.cancelled() and t.exception() is None:
            t.result().cleanup()
    task.add_done_callback(done)


async def tg_retry(make_call):
    """Вызов Telegram API с повторами при сетевых сбоях и флуд-лимите.
    make_call — функция без аргументов, создающая новый запрос (файл нужно открыть заново)."""
    for attempt in range(TG_RETRIES):
        try:
            return await make_call()
        except TelegramRetryAfter as e:
            if attempt == TG_RETRIES - 1:
                raise
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramNetworkError, TelegramServerError) as e:
            if attempt == TG_RETRIES - 1:
                raise
            log.info("telegram upload retry %d: %s", attempt + 1, e)
            await asyncio.sleep(3 * (attempt + 1))


class MediaService:
    """Скачивает видео/фото, загружает в служебный канал и отдаёт file_id.

    Одинаковые ссылки, запрошенные одновременно, скачиваются один раз.
    """

    def __init__(self, bot: Bot, downloader: Downloader, cache: Cache, storage_chat_id: int):
        self.bot = bot
        self.downloader = downloader
        self.cache = cache
        self.storage_chat_id = storage_chat_id
        self._inflight: dict[str, asyncio.Task] = {}

    def cached(self, url: str) -> Cached | None:
        hit = self.cache.get(cache_key(url))
        if hit is None and (mid := media_id(url)):
            hit = self.cache.get(mid)
        return hit

    def _task(self, url: str) -> asyncio.Task:
        key = media_id(url) or cache_key(url)
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch(url))
            self._inflight[key] = task
            task.add_done_callback(lambda _t: self._inflight.pop(key, None))
            # чтобы «Task exception was never retrieved» не сыпалось в лог
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return task

    async def get(self, url: str) -> Cached:
        hit = self.cached(url)
        if hit:
            return hit
        return await asyncio.shield(self._task(url))

    async def get_within(self, url: str, timeout: float) -> Cached | None:
        """Как get(), но ждёт не дольше timeout. Если не успели — None, а скачивание
        продолжается в фоне (следующий запрос получит готовый результат)."""
        hit = self.cached(url)
        if hit:
            return hit
        task = self._task(url)
        done, _ = await asyncio.wait({task}, timeout=timeout)
        return task.result() if done else None  # result() пробросит ошибку скачивания

    def _remember(self, item: Cached, *urls: str | None) -> None:
        """Сохранить под всеми ключами: исходная ссылка, полная ссылка и id поста."""
        keys = set()
        for u in urls:
            if u:
                keys.add(cache_key(u))
                if mid := media_id(u):
                    keys.add(mid)
        for k in keys:
            self.cache.put(k, item)

    async def _fetch(self, url: str) -> Cached:
        t0 = time.monotonic()
        full, dl_task = url, None
        if is_short(url):
            # Короткая ссылка vt.tiktok.com у каждого своя. Параллельно: качаем по ней
            # и раскрываем её (~0,6 с), чтобы найти пост в кэше по id. Нашёлся — отдаём
            # сразу, не нашёлся — скачивание уже идёт, ожидание не потеряно.
            dl_task = asyncio.create_task(self.downloader.download(url))
            full = await self.downloader.resolve(url)
            if full != url and (hit := self.cached(full)):
                _discard(dl_task)
                self._remember(hit, url)
                log.info("cache hit after resolve %s in %.1fs", url, time.monotonic() - t0)
                return hit

        item = None if dl_task else await self._fetch_direct(full)
        how = "direct"
        if item is None:
            how = "download"
            dl = await (dl_task or self.downloader.download(full))
            try:
                if dl.is_single_video:
                    item = await self._upload_video(dl)
                else:
                    album, audio = await asyncio.gather(
                        self._upload_album(dl.items, dl.page_url), self._upload_audio(dl))
                    if audio:
                        album.append({"t": "audio", "id": audio})
                    item = Cached(json.dumps(album), "album", dl.title, dl.page_url)
            finally:
                dl.cleanup()

        self._remember(item, url, full, item.url)
        log.info("ready %s via %s in %.1fs", url, how, time.monotonic() - t0)
        return item

    async def _fetch_direct(self, url: str) -> Cached | None:
        """Reels: отдаём Telegram прямую ссылку на mp4 — он скачивает её сам со своих
        быстрых серверов. Наш сервер не качает и не загружает файл — вдвое быстрее."""
        direct = await self.downloader.direct_video(url)
        if direct is None:
            return None
        try:
            msg = await self.bot.send_video(
                chat_id=self.storage_chat_id, video=direct.url, caption=direct.page_url or "",
                width=direct.width, height=direct.height, duration=direct.duration,
                supports_streaming=True, disable_notification=True, request_timeout=120,
            )
        except Exception as e:
            log.info("telegram could not fetch direct url (%s), downloading ourselves", e)
            return None
        for kind, obj in (("video", msg.video), ("animation", msg.animation), ("document", msg.document)):
            if obj:
                return Cached(obj.file_id, kind, direct.title, direct.page_url, thumb=direct.thumb)
        return None

    async def with_thumb(self, url: str, item: Cached, timeout: float) -> Cached:
        """Ссылка на обложку на CDN протухает через день-другой — обновляем её
        (не дольше timeout; не успели — обновление доделается в фоне)."""
        if item.is_album or not thumb_expired(item.thumb):
            return item
        key = "thumb:" + (media_id(url) or cache_key(url))
        task = self._inflight.get(key)
        if task is None:
            async def refresh():
                new = await self.downloader.fresh_thumb(item.url or url)
                if new:
                    item.thumb = new
                    self._remember(item, url, item.url)
                return item
            task = asyncio.create_task(refresh())
            self._inflight[key] = task
            task.add_done_callback(lambda _t: self._inflight.pop(key, None))
        done, _ = await asyncio.wait({task}, timeout=timeout)
        return task.result() if done else item

    @staticmethod
    def _input_media(f: MediaFile, caption: str | None):
        if f.kind == "photo":
            return InputMediaPhoto(media=FSInputFile(f.path), caption=caption)
        return InputMediaVideo(
            media=FSInputFile(f.path), caption=caption, width=f.width, height=f.height,
            duration=f.duration, supports_streaming=True,
        )

    @staticmethod
    def _file_id(msg) -> tuple[str, str]:
        if msg.photo:
            return "photo", msg.photo[-1].file_id
        if msg.video:
            return "video", msg.video.file_id
        if msg.animation:
            return "video", msg.animation.file_id
        if msg.document:
            return "video", msg.document.file_id
        raise RuntimeError("Telegram не вернул file_id")

    async def _upload_album(self, items: list[MediaFile], caption: str | None) -> list[dict]:
        """Альбомами по 10 (лимит Telegram); возвращает file_id в исходном порядке."""
        out: list[dict] = []
        for start in range(0, len(items), 10):
            chunk = items[start:start + 10]
            cap = (caption or "") if start == 0 else None
            if len(chunk) == 1:  # альбом должен содержать 2–10 элементов
                f = chunk[0]
                if f.kind == "photo":
                    msg = await tg_retry(lambda: self.bot.send_photo(
                        self.storage_chat_id, FSInputFile(f.path), caption=cap,
                        disable_notification=True, request_timeout=300))
                else:
                    msg = await tg_retry(lambda: self.bot.send_video(
                        self.storage_chat_id, FSInputFile(f.path), caption=cap, width=f.width,
                        height=f.height, duration=f.duration, supports_streaming=True,
                        disable_notification=True, request_timeout=300))
                msgs = [msg]
            else:
                msgs = await tg_retry(lambda: self.bot.send_media_group(
                    self.storage_chat_id,
                    [self._input_media(f, cap if i == 0 else None) for i, f in enumerate(chunk)],
                    disable_notification=True, request_timeout=300))
            for m in msgs:
                t, fid = self._file_id(m)
                out.append({"t": t, "id": fid})
        return out

    async def _upload_audio(self, dl: Downloaded) -> str | None:
        """Музыка фото-поста. Не загрузилась — отправим пост без неё."""
        if not dl.audio:
            return None
        try:
            msg = await tg_retry(lambda: self.bot.send_audio(
                self.storage_chat_id, FSInputFile(dl.audio), title=dl.audio_title,
                performer=dl.audio_author, disable_notification=True, request_timeout=120))
            return msg.audio.file_id
        except Exception as e:
            log.warning("music upload failed: %s", e)
            return None

    async def _upload_video(self, dl: Downloaded) -> Cached:
        f = dl.items[0]
        msg = await tg_retry(lambda: self.bot.send_video(
            chat_id=self.storage_chat_id,
            video=FSInputFile(f.path),
            caption=dl.page_url or "",
            width=f.width,
            height=f.height,
            duration=f.duration,
            supports_streaming=True,
            disable_notification=True,
            request_timeout=300,
        ))
        # (короткие видео без звука Telegram иногда считает GIF — animation)
        for kind, obj in (("video", msg.video), ("document", msg.document), ("animation", msg.animation)):
            if obj:
                return Cached(obj.file_id, kind, dl.title, dl.page_url, thumb=dl.thumb)
        raise RuntimeError("Telegram не вернул file_id")
