"""Скачивание видео и фото из TikTok / Instagram и коротких вертикальных видео с других сайтов.

* Видео — yt-dlp.
* Фото-посты TikTok и карусели Instagram (/p/…: фото и видео вперемешку) — gallery-dl.
* Временные ошибки (403 от CDN, 5xx, таймауты) повторяются автоматически.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

import yt_dlp

from .accounts import Accounts
from .alerts import alert, clear

log = logging.getLogger(__name__)

URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*(?:tiktok\.com|instagram\.com)/[^\s<>\"']+",
    re.IGNORECASE,
)

# Короткие вертикальные видео других сайтов: (ссылка, к какому виду её привести).
# Длинные ролики тех же сайтов сюда нарочно не подходят.
_SITE = r"https?://(?:[a-z0-9-]+\.)*"
SHORTS = [(re.compile(_SITE + p, re.IGNORECASE), to) for p, to in (
    (r"youtube\.com/shorts/([\w-]{11})", "https://www.youtube.com/shorts/{}"),
    (r"(?:vk\.com|vk\.ru|vkvideo\.ru)/[^\s<>\"']*?clip(-?\d+_\d+)", "https://vk.com/clip{}"),
    (r"rutube\.ru/shorts/([0-9a-f]{32})", "https://rutube.ru/video/{}/"),
    (r"(?:dzen\.ru|zen\.yandex\.ru)/shorts/([0-9a-f]{20,})", "https://dzen.ru/video/watch/{}"),
    (r"ok\.ru/clip/(\d+)", "https://ok.ru/video/{}"),
    (r"facebook\.com/reel/(\d+)", "https://www.facebook.com/reel/{}"),
    (r"(facebook\.com/share/[rv]/[\w-]+|fb\.watch/[\w-]+)", "https://{}/"),
    (r"(pin\.it/\w+)", "https://{}"),
    (r"pinterest\.[a-z.]+/pin/(?:[^\s/]*--)?(\d+)", "https://www.pinterest.com/pin/{}/"),
)]
SITES = "TikTok, Instagram, YouTube Shorts, VK Клипы, Rutube Shorts, Дзен, OK, Facebook Reels или Pinterest"


def _proxies(url: str) -> list[str | None]:
    """Через что качать: YT_PROXIES и RU_PROXIES — адреса через запятую, «direct» — напрямую."""
    if "youtube.com" in url:
        v = os.getenv("YT_PROXIES")
    else:
        v = os.getenv("RU_PROXIES") if re.search(r"//(vk\.com|rutube\.ru|dzen\.ru|ok\.ru)/", url) else None
    return [None if p.strip() == "direct" else p.strip() for p in (v or "direct").split(",") if p.strip()]


# Сначала — форматы БЕЗ водяного знака (у TikTok водяной знак есть только у
# формата с пометкой "watermarked"), предпочтительно H.264 для совместимости.
# Для Instagram — лучшее видео + звук со склейкой в mp4.
FORMAT = (
    "b[format_note!*=?watermark][vcodec~='^(avc|h264)'][ext=mp4]"
    "/b[format_note!*=?watermark][ext=mp4]"
    "/bv*[vcodec~='^(avc|h264)']+ba[ext=m4a]"
    "/bv*+ba"
    "/b[format_note!*=?watermark]"
    "/b"
)

# Остальные сайты отдают картинку и звук отдельно; выбираем то, что влезет в лимит Telegram
FORMAT_SHORTS = ("bv*[vcodec~='^(avc|h264)'][filesize_approx<?42M]+ba[ext=m4a]/b[vcodec~='^(avc|h264)'][ext=mp4][filesize_approx<?48M]"
                 "/bv*[filesize_approx<?42M]+ba/b[filesize_approx<?48M]/b")

# Повторы при временных ошибках: паузы перед 2-й и 3-й попыткой (сек)
RETRY_DELAYS = (2, 5)
_TRANSIENT = (
    "http error 403", "http error 429", "http error 5", "timed out", "timeout",
    "connection", "reset by peer", "remote end closed", "temporarily", "ssl",
    "giving up after", "unable to download video data", "read error", "incomplete",
)
_IMAGE_EXT = {".jpg", ".jpeg", ".png"}
_CONVERT_IMAGE_EXT = {".webp", ".heic", ".heif", ".avif"}
_AUDIO_EXT = {".mp3", ".m4a"}
_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}


# Вместо JSON пришла HTML-страница: /accounts/suspended/, /consent/ или проверка аккаунта
IG_ACCOUNT_BLOCKED = (
    "Instagram сейчас не пускает бота к этому посту. Попробуйте позже."
)


class DownloadError(Exception):
    """Ошибка с понятным пользователю текстом."""

    def __init__(self, text: str, transient: bool = False, ig_login: bool = False):
        self.ig_login = ig_login  # Instagram отказал со входом: стоит проверить аккаунт
        super().__init__(text)
        self.transient = transient  # имеет смысл повторить попытку


@dataclass
class MediaFile:
    path: Path
    kind: str  # "video" | "photo"
    width: int | None = None
    height: int | None = None
    duration: int | None = None


@dataclass
class Downloaded:
    tmpdir: Path
    title: str
    items: list[MediaFile]
    page_url: str | None = None  # чистая ссылка на оригинал, без меток отправителя
    thumb: str | None = None  # обложка на CDN (для строки inline-результата)
    audio: Path | None = None  # музыка фото-поста TikTok
    audio_title: str | None = None
    audio_author: str | None = None

    @property
    def is_single_video(self) -> bool:
        return len(self.items) == 1 and self.items[0].kind == "video"

    def cleanup(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)


def extract_url(text: str | None) -> str | None:
    m = URL_RE.search(text or "")
    if m:
        return m.group(0).rstrip(").,!?")
    found = [(m.start(), to.format(m.group(1))) for rx, to in SHORTS if (m := rx.search(text or ""))]
    return min(found)[1] if found else None


def is_tt_ig(url: str) -> bool:
    return bool(URL_RE.match(url))


def cache_key(url: str) -> str:
    """Нормализованный ключ: без query-параметров (igsh, utm и т.п.) и слеша в конце."""
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.").removeprefix("m.")
    return urlunsplit(("https", host, parts.path.rstrip("/"), "", ""))


# Короткие ссылки, которые сами по себе уникальны для каждого, кто поделился
_SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com")


def clean_url(url: str | None) -> str | None:
    """Ссылка без параметров (?igsh=, ?_t=, ?xtok=, utm_* и т.п.), по которым можно
    понять, кто поделился. Для коротких ссылок TikTok возвращает None — их нельзя
    очистить, не раскрыв редирект."""
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host in _SHORT_HOSTS or "/share/" in parts.path:
        return None
    return urlunsplit(("https", host, parts.path, "", ""))


# Посты-карусели и сторис: сторис yt-dlp не открывает даже с cookies, а gallery-dl открывает
_IG_GALLERY = ("/p/", "/stories/")

_TT_ID_RE = re.compile(r"/(?:video|photo)/(\d+)")
_IG_ID_RE = re.compile(r"/(?:p|reels?|tv)/([A-Za-z0-9_-]+)")


def media_id(url: str | None) -> str | None:
    """Идентификатор поста, не зависящий от формы ссылки: tiktok:<id> / ig:<shortcode>.
    Одно и то же видео, присланное разными людьми (у каждого своя короткая ссылка
    vt.tiktok.com, свой ?igsh=, /reel/ или /p/), попадёт в одну запись кэша."""
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if host.endswith("tiktok.com") and (m := _TT_ID_RE.search(parts.path)):
        return f"tiktok:{m.group(1)}"
    if host.endswith("instagram.com") and (m := _IG_ID_RE.search(parts.path)):
        return f"ig:{m.group(1)}"
    return None


def is_short(url: str) -> bool:
    return urlsplit(url).netloc.lower() in _SHORT_HOSTS


@dataclass
class DirectVideo:
    """Прямая ссылка на mp4 на CDN — Telegram может скачать её сам, без нашего сервера."""
    url: str
    title: str
    width: int | None
    height: int | None
    duration: int | None
    page_url: str | None
    thumb: str | None = None


def pick_thumb(info: dict) -> str | None:
    """Обложка в JPEG (Telegram надёжно показывает только его), иначе любая."""
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    for t in reversed(thumbs):  # yt-dlp сортирует от худшей к лучшей
        u = t["url"].lower()
        if ".jpg" in u or ".jpeg" in u:
            return t["url"]
    return info.get("thumbnail")


def thumb_expired(url: str | None) -> bool:
    """Ссылки на обложки на CDN подписаны и протухают: TikTok — x-expires=<unix>,
    Instagram — oe=<hex unix>."""
    if not url:
        return True
    q = parse_qs(urlsplit(url).query)
    try:
        if "x-expires" in q:
            return int(q["x-expires"][0]) < time.time() + 60
        if "oe" in q:
            return int(q["oe"][0], 16) < time.time() + 60
    except ValueError:
        pass
    return False


# Telegram сам скачивает файлы по URL только до 20 МБ
DIRECT_MAX_BYTES = 20 * 1024 * 1024
# Только готовый mp4 со звуком (без склейки) и в H.264
# (?: — Instagram часто не сообщает кодеки, такие форматы тоже подходят)
DIRECT_FORMAT = "b[ext=mp4][vcodec~='^(avc|h264)'][acodec!=?none]/b[ext=mp4][acodec!=?none]"

# Перекодирование тяжёлое: на слабом сервере одновременно — только одно
_FFMPEG_LOCK = threading.Semaphore(1)


def _is_transient(msg: str) -> bool:
    msg = msg.lower()
    return any(t in msg for t in _TRANSIENT)


class Downloader:
    def __init__(self, cookies_file: Path | None, max_file_mb: int, max_parallel: int):
        self.accounts = Accounts(cookies_file) if cookies_file else None
        self._other = threading.local()  # cookies запасного аккаунта на время одного повтора
        self.max_bytes = max_file_mb * 1024 * 1024
        self.sem = asyncio.Semaphore(max_parallel)

    @property
    def _cookies(self) -> str | None:
        return getattr(self._other, "file", None) or (self.accounts.file() if self.accounts else None)

    async def download(self, url: str) -> Downloaded:
        """Скачать с повторами: временные ошибки (403 от CDN TikTok, сеть) обычно
        проходят через пару секунд."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                async with self.sem:
                    return await asyncio.to_thread(self._download_sync, url)
            except DownloadError as e:
                if not e.transient or attempt == len(RETRY_DELAYS):
                    raise
                delay = RETRY_DELAYS[attempt]
                log.info("retry %d for %s in %ss: %s", attempt + 1, url, delay, e)
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def resolve(self, url: str) -> str:
        """Раскрыть короткую ссылку vt.tiktok.com в полную (без меток). Не вышло — исходная."""
        if not is_short(url):
            return url
        full = await asyncio.to_thread(_resolve, url)
        return clean_url(full) or url

    async def direct_video(self, url: str) -> DirectVideo | None:
        """Быстрый путь для Reels: узнать прямую ссылку на mp4, не скачивая файл.
        None — если такого формата нет (тогда качаем обычным путём)."""
        if "instagram.com" not in url.lower() or any(x in url.lower() for x in _IG_GALLERY):
            return None  # /p/ может быть каруселью — её разбирает gallery-dl
        try:
            async with self.sem:
                return await asyncio.to_thread(self._direct_sync, url)
        except Exception as e:
            log.info("direct path unavailable for %s: %s", url, e)
            return None

    def _direct_sync(self, url: str) -> DirectVideo | None:
        opts = {"format": DIRECT_FORMAT, "quiet": True, "no_warnings": True,
                "noplaylist": True, "socket_timeout": 20}
        attempts = [None] + ([self._cookies] if self._cookies else [])
        info = None
        for cookiefile in attempts:
            try:
                with yt_dlp.YoutubeDL(dict(opts, cookiefile=cookiefile) if cookiefile else opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                break
            except yt_dlp.utils.DownloadError:
                continue
        if not info or info.get("_type") == "playlist" or not info.get("url"):
            return None
        size = info.get("filesize") or info.get("filesize_approx")
        if size and size > DIRECT_MAX_BYTES:
            return None
        return DirectVideo(
            url=info["url"], title=info.get("title") or "Видео",
            width=_int(info.get("width")), height=_int(info.get("height")),
            duration=_int(info.get("duration")), page_url=clean_url(info.get("webpage_url")),
            thumb=pick_thumb(info),
        )

    async def fresh_thumb(self, url: str) -> str | None:
        """Новая ссылка на обложку (старые на CDN протухают) — без скачивания видео."""
        def run():
            opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20,
                    "simulate": True, "ignore_no_formats_error": True}
            # Instagram: как и при скачивании — сначала без cookies, потом с ними
            attempts = [None]
            if "instagram.com" in url.lower() and self._cookies:
                attempts.append(self._cookies)
            for cookiefile in attempts:
                try:
                    with yt_dlp.YoutubeDL(dict(opts, cookiefile=cookiefile) if cookiefile else opts) as ydl:
                        if thumb := pick_thumb(ydl.extract_info(url, download=False) or {}):
                            return thumb
                except yt_dlp.utils.DownloadError as e:
                    log.info("thumb attempt failed (cookies=%s): %s", bool(cookiefile), e)
            return None
        try:
            return await asyncio.to_thread(run)
        except Exception as e:
            log.info("thumb refresh failed for %s: %s", url, e)
            return None

    @staticmethod
    def warmup() -> None:
        """Первый запуск yt-dlp медленный (импорт экстракторов, TLS-библиотеки):
        ~10 с против ~2 с. Делаем это заранее, при старте бота, а не на первом пользователе."""
        from yt_dlp.extractor import get_info_extractor
        for name in ("TikTok", "TikTokVM", "Instagram", "InstagramIOS"):
            try:
                get_info_extractor(name)
            except Exception:
                pass
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "simulate": True}) as ydl:
                ydl.extract_info("https://www.tiktok.com/@scout2015/video/6718335390845095173",
                                 download=False)
        except Exception as e:
            log.info("warmup extract failed (не страшно): %s", e)

    # ---------- маршрутизация ----------

    def _download_sync(self, url: str) -> Downloaded:
        try:
            r = self._download_once(url)
        except DownloadError as e:
            other = self.accounts.failed() if e.ig_login and self.accounts else None
            if not other:
                raise
            log.info("instagram refused %s, trying the other account", url)
            self._other.file = other
            try:
                r = self._download_once(url)
            except DownloadError as e2:
                if e2.ig_login:
                    self.accounts.spare_failed(other)
                raise
            finally:
                self._other.file = None
        if "/stories/" in url:  # сторис без входа не бывает, значит, вход работает
            self.accounts.worked()
        if "youtube.com" in url:
            clear("yt", "✅ FedKekTok: YouTube снова отдаёт видео.")
        return r

    def _download_once(self, url: str) -> Downloaded:
        low = url.lower()
        is_tiktok = "tiktok.com" in low
        is_ig = "instagram.com" in low

        if is_tiktok and "/photo/" in low:
            return self._gallery(url, "TikTok")
        # Пост Instagram (/p/) может быть каруселью фото+видео — gallery-dl берёт всё.
        # Без cookies Instagram не отдаёт посты gallery-dl'у, тогда пробуем yt-dlp.
        gallery_err = None
        if is_ig and any(x in low for x in _IG_GALLERY) and self._cookies:
            try:
                return self._gallery(url, "Instagram")
            except DownloadError as e:
                if e.transient:
                    raise
                gallery_err = e
                log.info("gallery-dl failed for %s, falling back to yt-dlp", url)

        try:
            return self._ytdlp(url)
        except DownloadError as e:
            if gallery_err:  # у gallery-dl причина обычно понятнее
                raise gallery_err from e
            cause = str(e.__cause__ or "").lower()
            # Короткая ссылка vt.tiktok.com раскрылась в фото-пост — yt-dlp его не умеет
            if is_tiktok and "/photo/" in cause:
                return self._gallery(url, "TikTok")
            # Пост/рилс Instagram без видео — это фото
            if is_ig and "no video formats" in cause and self._cookies:
                return self._gallery(url, "Instagram")
            raise

    # ---------- yt-dlp: одиночное видео ----------

    def _ytdlp(self, url: str) -> Downloaded:
        tmpdir = Path(tempfile.mkdtemp(prefix="dl_"))
        opts = {
            "outtmpl": str(tmpdir / "%(id)s.%(ext)s"),
            "format": FORMAT,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "playlist_items": "1",
            "max_filesize": self.max_bytes,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": 30,
            "retries": 3,
        }
        # Instagram: сначала пробуем без cookies (публичные Reels так работают, а
        # авторизованный путь в yt-dlp иногда ломается), с cookies — только если не вышло.
        attempts = [{}]
        if "instagram.com" in url.lower() and self._cookies:
            attempts.append({"cookiefile": self._cookies})
        if not is_tt_ig(url):
            opts["format"] = FORMAT_SHORTS
            attempts = [{"proxy": p} if p else {} for p in _proxies(url)]

        info = None
        for i, extra in enumerate(attempts):
            run_opts = dict(opts, **extra)
            try:
                with yt_dlp.YoutubeDL(run_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                break
            except yt_dlp.utils.DownloadError as e:
                log.warning("yt-dlp failed (%s, cookies=%s, attempt %s): %s", url, "cookiefile" in extra, i + 1, e)
                for p in tmpdir.iterdir():
                    p.unlink(missing_ok=True)
                if i + 1 < len(attempts):
                    continue
                shutil.rmtree(tmpdir, ignore_errors=True)
                self._raise_friendly(e, url)

        if info and info.get("_type") == "playlist" and info.get("entries"):
            info = next(iter(info["entries"]))
        info = info or {}

        files = [p for p in tmpdir.iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise DownloadError(
                f"Видео больше {self.max_bytes // 1024 // 1024} МБ, Telegram не даст его отправить."
            )
        path = max(files, key=lambda p: p.stat().st_size)
        if path.stat().st_size > self.max_bytes:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise DownloadError("Видео слишком большое для Telegram.")

        width, height, duration = (_int(info.get(k)) for k in ("width", "height", "duration"))
        if not (width and height and duration):
            # У прогрессивных mp4 Instagram yt-dlp не знает размеров — спрашиваем ffprobe,
            # иначе Telegram покажет видео квадратным.
            probe = _ffprobe(path)
            width, height, duration = width or probe["w"], height or probe["h"], duration or probe["d"]

        return Downloaded(
            tmpdir=tmpdir,
            title=info.get("title") or "Видео",
            items=[MediaFile(path, "video", width, height, duration)],
            # webpage_url — уже раскрытый адрес (для vt.tiktok.com — полный), чистим параметры
            # у других сайтов ссылка уже приведена к чистому виду, а номер ролика бывает после «?»
            page_url=clean_url(info.get("webpage_url")) if is_tt_ig(url) else url,
            thumb=pick_thumb(info),
        )

    # ---------- gallery-dl: фото-посты и карусели ----------

    def _gallery(self, url: str, site: str) -> Downloaded:
        tmpdir = Path(tempfile.mkdtemp(prefix="ga_"))
        # Имена 001.jpg, 002.mp4 … — сохраняют порядок поста
        cmd = ["gallery-dl", "--quiet", "-f", "{num:>03}.{extension}", "-D", str(tmpdir)]
        if site == "TikTok":
            # Музыка приходит отдельным файлом 000.mp3; --Print печатает её название и автора
            cmd += ["-o", "audio=true", "--Print", "{music[title]}\t{music[authorName]}"]
        elif self._cookies:
            cmd += ["--cookies", self._cookies]
        try:
            proc = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise DownloadError(f"{site} слишком долго отвечает, попробуйте позже.", transient=True) from e

        items: list[MediaFile] = []
        audio = None
        for p in sorted(tmpdir.iterdir()):
            ext = p.suffix.lower()
            if ext in _IMAGE_EXT:
                items.append(MediaFile(p, "photo"))
            elif ext in _CONVERT_IMAGE_EXT:
                jpg = p.with_suffix(".jpg")
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(p), "-q:v", "2", str(jpg)],
                               capture_output=True, timeout=60)
                if jpg.is_file():
                    items.append(MediaFile(jpg, "photo"))
            elif ext in _AUDIO_EXT:
                audio = p
            elif ext in _VIDEO_EXT:
                video = self._ensure_h264(p)
                if video and video.stat().st_size <= self.max_bytes:
                    probe = _ffprobe(video)
                    items.append(MediaFile(video, "video", probe["w"], probe["h"], probe["d"]))

        if not items:
            err = proc.stderr[-500:]
            log.warning("gallery-dl failed (%s): rc=%s %s", url, proc.returncode, err)
            shutil.rmtree(tmpdir, ignore_errors=True)
            if "login" in err.lower():
                raise DownloadError(
                    "Instagram сейчас не пускает бота к этому посту. Попробуйте позже.", ig_login=True
                )
            if site == "Instagram" and "jsondecodeerror" in err.lower():
                raise DownloadError(IG_ACCOUNT_BLOCKED, ig_login=True)
            raise DownloadError(
                ("Эта сторис уже исчезла или доступна не всем." if "/stories/" in url else
                 f"Не удалось скачать пост из {site}. Проверьте ссылку: он мог быть удалён или закрыт."), transient=_is_transient(err)
            )

        return Downloaded(
            tmpdir=tmpdir,
            title=f"Пост из {site}",
            items=items,
            page_url=clean_url(_resolve(url)),
            audio=audio,
            audio_title=_music_field(proc.stdout, 0),
            audio_author=_music_field(proc.stdout, 1),
        )

    @staticmethod
    def _ensure_h264(path: Path) -> Path | None:
        """VP9/HEVC из каруселей Instagram плохо играет в Telegram на iPhone — перекодируем."""
        if _ffprobe(path)["codec"] in ("h264", None):
            return path
        out = path.with_name(path.stem + "_h264.mp4")
        # superfast — в ~2 раза быстрее veryfast при почти том же качестве; звук обычно
        # уже AAC — копируем без перекодирования
        audio = ["-c:a", "copy"] if _audio_codec(path) == "aac" else ["-c:a", "aac"]
        with _FFMPEG_LOCK:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-c:v", "libx264",
                 "-preset", "superfast", "-crf", "24", "-pix_fmt", "yuv420p", "-threads", "2",
                 *audio, "-movflags", "+faststart", str(out)],
                capture_output=True, timeout=300,
            )
        return out if out.is_file() else None

    @staticmethod
    def _raise_friendly(e: Exception, url: str):
        msg = str(e).lower()
        if not is_tt_ig(url):
            if "not a bot" in msg:
                alert("yt", "⚠️ FedKekTok: YouTube просит подтвердить «не бот» через все выходы. Shorts пока не скачиваются, "
                            "обычно это проходит само. Снова напишу, когда заработает или через 6 часов.")
                raise DownloadError("YouTube сейчас не пускает бота. Попробуйте ещё раз через час.") from e
            if "no video" in msg or "unsupported url" in msg:
                raise DownloadError("По этой ссылке не нашлось видео.") from e
            if any(x in msg for x in ("private", "login", "log in", "cookies", "registered")):
                raise DownloadError("Это видео открывается только после входа в аккаунт, боту оно недоступно.") from e
            if any(x in msg for x in ("unavailable", "deleted", "removed", "not available", "not exist")):
                raise DownloadError("Это видео удалено или недоступно.") from e
        if "ip address is blocked" in msg or "not available in your" in msg:
            raise DownloadError("Это видео закрыто для страны, где работает бот.") from e
        if "video not available, status code" in msg:
            # TikTok сам отказался отдавать видео (например, 10231): обычно оно
            # ограничено по стране сервера, удалено или скрыто автором
            raise DownloadError(
                "TikTok не отдаёт это видео: оно удалено, скрыто или закрыто для страны, где работает бот."
            ) from e
        if "private" in msg:
            raise DownloadError("Это закрытое видео, скачать его нельзя.") from e
        if "[instagram]" in msg and "failed to parse json" in msg:
            raise DownloadError(IG_ACCOUNT_BLOCKED, ig_login=True) from e
        if "instagram" in msg and ("http error 429" in msg or "wait a few minutes" in msg):  # лимит вторым аккаунтом не обходим
            raise DownloadError("Instagram просит бота подождать. Попробуйте позже.") from e
        if ("login" in msg or "cookies" in msg or "rate-limit" in msg
                or ("[instagram]" in msg and "no video formats" in msg)):
            raise DownloadError("Instagram не отдал этот пост: он закрыт, удалён или виден не всем.", ig_login=True) from e
        raise DownloadError(
            "Не удалось скачать видео. Проверьте ссылку или попробуйте позже.", transient=_is_transient(msg)
        ) from e


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _resolve(url: str) -> str | None:
    """Раскрыть короткую ссылку (vt.tiktok.com/…) в полный адрес."""
    if urlsplit(url).netloc.lower() not in _SHORT_HOSTS:
        return url
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:  # TikTok может ответить 403 на HEAD, но адрес уже раскрыт
        return e.geturl()
    except Exception:
        return None


def _music_field(stdout: str, idx: int) -> str | None:
    """Поле из строки «название<TAB>автор» (см. --Print в _gallery)."""
    parts = (stdout or "").split("\n", 1)[0].split("\t")
    value = parts[idx].strip() if len(parts) == 2 else ""
    return value[:64] if value and value != "None" else None


def _audio_codec(path: Path) -> str | None:
    try:
        return subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip() or None
    except Exception:
        return None


def _ffprobe(path: Path) -> dict:
    res = {"w": None, "h": None, "d": None, "codec": None}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout
        data = json.loads(out or "{}")
        stream = (data.get("streams") or [{}])[0]
        dur = (data.get("format") or {}).get("duration")
        res.update(w=stream.get("width"), h=stream.get("height"),
                   d=round(float(dur)) if dur else None, codec=stream.get("codec_name"))
    except Exception:
        pass
    return res
