import asyncio
import hashlib
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InlineQueryResultsButton,
    InputMediaAnimation,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    InputRichBlockAudio,
    InputRichBlockPhoto,
    InputRichBlockSlideshow,
    InputRichBlockVideo,
    InputRichMessage,
    InputRichMessageContent,
    InputTextMessageContent,
    Message,
    ReplyParameters,
)

from .config import load_config
from .accounts import STATES, account_id
from .downloader import SITES, DownloadError, Downloader, extract_url
from .storage import Cache, Cached, MediaService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

cfg = load_config()
router = Router()
media: MediaService | None = None

HELP = (
    "Пришлите ссылку, и я верну видео прямо сюда.\n\n"
    "<b>Видео и фото:</b> TikTok и Instagram, без водяных знаков.\n"
    "<b>Короткие видео:</b> YouTube Shorts, VK Клипы, Rutube Shorts, Дзен, OK, Facebook Reels, Pinterest.\n\n"
    "<b>В чате с друзьями:</b> наберите <code>@{username} </code>, вставьте ссылку и нажмите на появившееся видео."
)


def allowed(user_id: int | None) -> bool:
    return not cfg.allowed_users or (user_id in cfg.allowed_users)


def error_text(e: Exception) -> str:
    if isinstance(e, DownloadError):
        return f"❌ {e}"
    log.exception("unexpected error", exc_info=e)
    return "❌ Что-то пошло не так. Попробуйте ещё раз позже."


# ---------- Личный чат ----------

@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_start(message: Message, bot: Bot):
    me = await bot.get_me()
    await message.answer(HELP.format(username=me.username))


@router.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"ID этого чата: <code>{message.chat.id}</code>")


@router.channel_post(Command("id"))
async def channel_id(post: Message):
    """Напишите /id в канале, где бот — админ, чтобы узнать STORAGE_CHAT_ID."""
    await post.answer(f"STORAGE_CHAT_ID=<code>{post.chat.id}</code>")


@router.message(F.chat.type == "private", F.document)
async def on_cookies(message: Message, bot: Bot):
    """Админ присылает cookies.txt (формат Netscape) — сохраняем для Instagram."""
    if not message.from_user or message.from_user.id not in cfg.admin_ids:
        return await message.answer(f"Пришлите ссылку на короткое видео: {SITES}.")
    doc = message.document
    if doc.file_size and doc.file_size > 1024 * 1024:
        return await message.answer("❌ Файл слишком большой для cookies.txt")

    buf = await bot.download(doc)
    try:
        text = buf.read().decode("utf-8")
    except UnicodeDecodeError:
        return await message.answer("❌ Это не текстовый файл cookies.txt")

    if not account_id(text):
        return await message.answer(
            "❌ В файле нет входа в Instagram.\n"
            "Войдите в Instagram в браузере и выгрузите cookies в формате Netscape на странице instagram.com."
        )
    acc = media.downloader.accounts
    uid, active = acc.add(text)
    log.info("instagram cookies updated by %s", message.from_user.id)

    # Файл с сессией не стоит хранить в переписке
    try:
        await message.delete()
    except Exception:
        pass
    state = await asyncio.to_thread(acc.check, uid)
    await message.answer(f"Аккаунт …{uid[-3:]} сохранён: {STATES[state]}. " + ("Он рабочий." if active else "Он запасной.") + "\nВсе аккаунты: /cookies")


def _cookies_view() -> tuple[str, InlineKeyboardMarkup]:
    acc = media.downloader.accounts
    cur = acc.current()
    ids = ([cur] if cur else []) + acc.spares()
    text = "<b>Аккаунты Instagram</b>\n\n" + ("\n".join(
        f"…{u[-3:]}: {'рабочий' if u == cur else 'запасной'}, {STATES[acc.states.get(u, 'unknown')]}" for u in ids) or "Ни одного нет.")
    text += ("\n\nЕсли вход у рабочего истечёт, возьму запасной сам. Если Instagram его заблокирует, напишу вам и подожду."
             "\nДобавить или обновить: пришлите файл cookies.txt.")
    rows = [[InlineKeyboardButton(text=f"Проверить …{u[-3:]}", callback_data=f"ck:test:{u}")]
            + ([] if u == cur else [InlineKeyboardButton(text="Сделать рабочим", callback_data=f"ck:use:{u}")]) for u in ids]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.chat.type == "private", Command("cookies"))
async def cmd_cookies(message: Message):
    if message.from_user.id not in cfg.admin_ids or media is None:
        return await message.answer(f"Пришлите ссылку на короткое видео: {SITES}.")
    text, kb = _cookies_view()
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("ck:"))
async def on_cookies_button(callback: CallbackQuery):
    if callback.from_user.id not in cfg.admin_ids or media is None:
        return await callback.answer()
    _, what, uid = callback.data.split(":")
    acc = media.downloader.accounts
    if uid not in [acc.current(), *acc.spares()]:
        return await callback.answer("Этого аккаунта уже нет.", show_alert=True)
    state = await asyncio.to_thread(acc.check, uid)
    if what == "use" and state == "ok":
        acc.activate(uid)
    await callback.answer(f"…{uid[-3:]}: {STATES[state]}" + (". Рабочим не сделал" if what == "use" and state != "ok" else ""), show_alert=state != "ok")
    text, kb = _cookies_view()
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:  # ничего не изменилось
        pass


STATUS_DELAY = 1.0


@router.message(F.chat.type == "private", F.text)
async def on_link(message: Message, bot: Bot):
    if not allowed(message.from_user and message.from_user.id):
        return await message.answer("⛔ У вас нет доступа к этому боту.")
    url = extract_url(message.text)
    if not url:
        return await message.answer(f"Пришлите ссылку на короткое видео: {SITES}.")
    if media is None:
        return await message.answer("⚙️ Бот не настроен: не задан STORAGE_CHAT_ID.")

    # Скачивание стартует сразу; «⏳ Скачиваю…» показываем, только если оно идёт дольше
    # секунды — быстрые ответы приходят без лишнего сообщения и лишних запросов.
    status = None
    task = asyncio.ensure_future(media.get(url))
    done, _ = await asyncio.wait({task}, timeout=STATUS_DELAY)
    if not done:
        # Вызовы aiogram — не корутины, asyncio.gather их не принимает; по очереди.
        try:
            status = await message.reply("⏳ Скачиваю…")
            await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_VIDEO)
        except Exception as e:
            log.info("status message failed: %s", e)
    try:
        item = await task
    except Exception as e:
        text = error_text(e)
        return await (status.edit_text(text) if status else message.reply(text))

    if item.is_rich:
        # Одно сообщение-карусель с перелистыванием (rich message со слайдшоу)
        try:
            await bot.send_rich_message(
                chat_id=message.chat.id, rich_message=slideshow(item),
                reply_parameters=ReplyParameters(message_id=message.message_id),
            )
        except Exception as e:  # на всякий случай — старый способ, альбомами
            log.warning("rich slideshow failed, sending albums: %s", e)
            await _send_albums(message, item)
    elif item.is_album:
        await _send_albums(message, item)
    elif item.kind == "video":
        await message.reply_video(item.file_id, supports_streaming=True)
    elif item.kind == "animation":
        await message.reply_animation(item.file_id)
    else:
        await message.reply_document(item.file_id)
    if status:
        try:
            await status.delete()
        except Exception:
            pass


async def _send_albums(message: Message, item: Cached):
    entries = item.album
    for start in range(0, len(entries), 10):  # альбом — максимум 10 элементов
            chunk = entries[start:start + 10]
            if len(chunk) == 1:
                t, fid = chunk[0]
                await (message.reply_photo(fid) if t == "photo"
                       else message.reply_video(fid, supports_streaming=True))
            else:
                await message.reply_media_group([_input_media(t, fid) for t, fid in chunk])


# В rich message — не больше 50 медиа, одно место оставляем музыке
SLIDESHOW_MAX = 49


def slideshow(item: Cached) -> InputRichMessage:
    """Пост целиком одним сообщением: фото и видео листаются свайпом, под ними музыка."""
    blocks = []
    for t, fid in item.album[:SLIDESHOW_MAX]:
        if t == "photo":
            blocks.append(InputRichBlockPhoto(photo=InputMediaPhoto(media=fid)))
        else:
            blocks.append(InputRichBlockVideo(video=InputMediaVideo(media=fid, supports_streaming=True)))
    if len(blocks) > 1:
        blocks = [InputRichBlockSlideshow(blocks=blocks)]
    if item.audio:
        blocks.append(InputRichBlockAudio(audio=InputMediaAudio(media=item.audio)))
    return InputRichMessage(blocks=blocks)


# ---------- Inline-режим: @bot <ссылка> в любом чате ----------

# Сколько ждать скачивания, прежде чем ответить на inline-запрос. Telegram ждёт ответ
# ~10 секунд; если не успели — показываем «заглушку», а скачивание продолжается в фоне.
INLINE_WAIT = 7.0


def _rid(prefix: str, url: str) -> str:
    return f"{prefix}:{hashlib.sha1(url.encode()).hexdigest()[:32]}"


def _input_media(t: str, fid: str):
    if t == "photo":
        return InputMediaPhoto(media=fid)
    return InputMediaVideo(media=fid, supports_streaming=True)


# Пустая клавиатура: явно убирает кнопку «⏳ Загружаю…» после подмены сообщения
NO_MARKUP = InlineKeyboardMarkup(inline_keyboard=[])


# Заглушка, пока видео грузится: без ссылки, чтобы не светить исходный URL
LOADING_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="⏳ Загружаю…", callback_data="noop")]]
)


def album_page(item: Cached, idx: int):
    """Элемент №idx альбома + кнопки ◀ N/M ▶ (в inline-режиме альбом отправить нельзя)."""
    entries = item.album
    n = len(entries)
    idx %= n
    rows = []
    if n > 1:
        rows.append([
            InlineKeyboardButton(text="◀", callback_data=f"ph:{item.ref}:{(idx - 1) % n}"),
            InlineKeyboardButton(text=f"{idx + 1}/{n}", callback_data="pg"),
            InlineKeyboardButton(text="▶", callback_data=f"ph:{item.ref}:{(idx + 1) % n}"),
        ])
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    t, fid = entries[idx]
    return _input_media(t, fid), markup


@router.callback_query(F.data.startswith("ph:"))
async def on_album_page(callback: CallbackQuery, bot: Bot):
    _, ref, idx = callback.data.split(":")
    item = media.cache.get_by_ref(ref) if media else None
    if not item or not item.is_album:
        return await callback.answer("Пост устарел, отправьте ссылку заново", show_alert=True)
    page, markup = album_page(item, int(idx))
    try:
        if callback.inline_message_id:
            await bot.edit_message_media(
                inline_message_id=callback.inline_message_id, media=page, reply_markup=markup
            )
        elif callback.message:
            await callback.message.edit_media(media=page, reply_markup=markup)
    except Exception as e:  # например «message is not modified» при двойном клике
        log.debug("album page edit failed: %s", e)
    await callback.answer()


def cached_result(url: str, item: Cached):
    """Готовый результат для строки inline: превью видео/фото, нажал — отправилось."""
    rid = _rid("c", url)
    if item.is_rich:
        # Карусель одним сообщением со свайпом (rich message со слайдшоу)
        n = len(item.album)
        title = f"🖼 Отправить всё: {n} фото и видео" if n > 1 else "🖼 Отправить с музыкой"
        desc = "Фото и видео листаются свайпом" if n > 1 else None
        content = InputRichMessageContent(rich_message=slideshow(item))
        t, fid = item.album[0]
        if t == "photo":  # превью первым фото; фото на телефоне отправляются тапом
            return InlineQueryResultCachedPhoto(
                id=rid, photo_file_id=fid, title=title, description=desc,
                input_message_content=content,
            )
        return InlineQueryResultArticle(id=rid, title=title, description=desc,
                                        input_message_content=content)
    if item.is_album:  # пост из одного фото/видео
        t, fid = item.album[0]
        if t == "photo":
            return InlineQueryResultCachedPhoto(id=rid, photo_file_id=fid, title="🖼 Отправить")
        return InlineQueryResultCachedVideo(id=rid, video_file_id=fid, title="📥 Отправить видео")
    # Одиночное видео — не «видео-результат», а обычная строка с обложкой. На телефоне
    # тап по видео-результату открывает предпросмотр, а тап по такой строке сразу
    # отправляет сообщение; бот тут же подменяет его на видео (on_chosen, file_id в кэше).
    return InlineQueryResultArticle(
        id=_rid("v", url),
        title="📥 Отправить видео",
        description=(item.title or "")[:100] or None,
        thumbnail_url=item.thumb or None,
        input_message_content=InputTextMessageContent(message_text="⏳"),
        # Кнопка обязательна: без неё Telegram не даст inline_message_id для подмены.
        reply_markup=LOADING_MARKUP,
    )


@router.callback_query(F.data == "noop")
async def on_noop(callback: CallbackQuery):
    await callback.answer("Загружается, подождите пару секунд")


@router.callback_query(F.data == "pg")
async def on_counter(callback: CallbackQuery):
    await callback.answer()


@router.inline_query()
async def on_inline(query: InlineQuery, bot: Bot):
    help_btn = InlineQueryResultsButton(text="Как пользоваться ботом", start_parameter="help")
    if not allowed(query.from_user.id) or media is None:
        return await query.answer([], cache_time=5, is_personal=True, button=help_btn)

    url = extract_url(query.query)
    if not url:
        return await query.answer([], cache_time=5, is_personal=True, button=help_btn)

    # Ждём скачивания прямо здесь, чтобы в строке сразу было превью видео:
    # нажал на него — и оно отправилось.
    try:
        item = await media.get_within(url, INLINE_WAIT)
    except Exception as e:
        text = error_text(e)
        if len(text) > 64:  # лимит текста кнопки
            text = text[:63] + "…"
        return await _safe_answer(
            query, [], cache_time=0, is_personal=True,
            button=InlineQueryResultsButton(text=text, start_parameter="help"),
        )

    if item:
        # Протухшую обложку обновляем, но ждём не дольше 2 с — иначе ответим без неё,
        # а новая будет готова к следующему разу
        item = await media.with_thumb(url, item, timeout=2.0)
        results = [cached_result(url, item)]
    else:
        # Не успели за INLINE_WAIT (длинное видео, повторные попытки) — даём «заглушку»:
        # когда её выберут, заменим сообщение на видео (нужен /setinlinefeedback).
        results = [
            InlineQueryResultArticle(
                id=_rid("d", url),
                title="⏳ Ещё скачивается. Нажмите, видео появится само",
                description="Или подождите пару секунд и вставьте ссылку заново",
                input_message_content=InputTextMessageContent(message_text="⏳ Загружаю…"),
                # Кнопка обязательна: без неё Telegram не даст inline_message_id для редактирования.
                reply_markup=LOADING_MARKUP,
            )
        ]
    await _safe_answer(query, results, cache_time=0, is_personal=True)


async def _safe_answer(query: InlineQuery, results, **kwargs):
    try:
        await query.answer(results, **kwargs)
    except TelegramBadRequest as e:  # «query is too old» — пользователь уже ушёл
        log.info("inline answer failed: %s", e)


@router.chosen_inline_result(F.result_id.startswith("d:") | F.result_id.startswith("v:"))
async def on_chosen(chosen: ChosenInlineResult, bot: Bot):
    if not chosen.inline_message_id or media is None:
        return
    url = extract_url(chosen.query)
    try:
        item = await media.get(url)
        if item.is_rich:
            # Заглушку «⏳» меняем сразу на карусель со свайпом
            try:
                await bot.edit_message_text(
                    inline_message_id=chosen.inline_message_id,
                    rich_message=slideshow(item), reply_markup=NO_MARKUP,
                )
                return
            except TelegramBadRequest as e:
                log.warning("rich slideshow edit failed, using pager: %s", e)
            new_media, markup = album_page(item, 0)
        elif item.is_album:
            new_media, markup = album_page(item, 0)
        else:
            if item.kind == "video":
                new_media = InputMediaVideo(media=item.file_id, supports_streaming=True)
            elif item.kind == "animation":
                new_media = InputMediaAnimation(media=item.file_id)
            else:
                new_media = InputMediaDocument(media=item.file_id)
            markup = None
        await bot.edit_message_media(
            inline_message_id=chosen.inline_message_id,
            media=new_media,
            reply_markup=markup or NO_MARKUP,
        )
    except Exception as e:
        try:
            await bot.edit_message_text(
                inline_message_id=chosen.inline_message_id,
                text=error_text(e),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            )
        except Exception:
            log.exception("failed to edit inline message")


async def main():
    global media
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    if cfg.storage_chat_id is None:
        log.warning(
            "STORAGE_CHAT_ID не задан. Добавьте бота админом в приватный канал, "
            "напишите там /id и пропишите полученное число в .env"
        )
    else:
        media = MediaService(
            bot,
            Downloader(cfg.cookies_file, cfg.max_file_mb, cfg.max_parallel),
            Cache(cfg.data_dir / "cache.sqlite3"),
            cfg.storage_chat_id,
        )
    log.info(
        "instagram cookies: %s (%s)",
        cfg.cookies_file,
        "есть" if cfg.cookies_file.is_file() else "нет — Reels работать не будут",
    )
    if not cfg.admin_ids:
        log.warning("ADMIN_IDS не задан — загрузка cookies через бота отключена")

    # Прогрев yt-dlp в фоне — первый пользователь не будет ждать лишние ~8 секунд
    warm = asyncio.create_task(asyncio.to_thread(Downloader.warmup))
    warm.add_done_callback(lambda t: log.info("yt-dlp warmed up"))

    dp = Dispatcher()
    dp.include_router(router)
    me = await bot.get_me()
    log.info("started as @%s", me.username)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
