"""
Telegram-бот.

    python -m pardus.bot

Аппарат, о котором идёт речь, запоминается для пользователя: явно названный
в вопросе или выбранный кнопкой. Сменить — командой /device или назвав
другой аппарат в вопросе.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .assistant import Answer, format_plain
from .config import get_settings
from .devices import BOTH, COMMON, DEVICE_NAMES, PARDUS_R, PARDUS_U
from .factory import App, create_app, reload_index

log = logging.getLogger("pardus.bot")

TG_LIMIT = 4000

DEVICE_KEYBOARD = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("Пардус-Р", callback_data=f"dev:{PARDUS_R}"),
        InlineKeyboardButton("Пардус-У", callback_data=f"dev:{PARDUS_U}"),
    ],
    [InlineKeyboardButton("Сравнить оба", callback_data=f"dev:{BOTH}")],
])

START_TEXT = (
    "Здравствуйте! Я консультант по рентгеновским системам «Пардус».\n\n"
    "Отвечаю по официальной документации: руководствам по эксплуатации, паспортам, "
    "регистрационным удостоверениям, документации детектора FRV1417W и ПО FutureView.\n\n"
    "– «Пардус-Р» — портативный острофокусный аппарат\n"
    "– «Пардус-У» — переносной аппарат\n\n"
    "Выберите аппарат или просто задайте вопрос, назвав его."
)

HELP_TEXT = (
    "Примеры вопросов:\n"
    "– Какой диапазон анодного напряжения у Пардус-У?\n"
    "– Сколько весит Пардус-Р?\n"
    "– Чем Пардус-Р отличается от Пардус-У?\n"
    "– Можно ли снимать детей на Пардус-У?\n"
    "– Как отправить снимок на PACS?\n"
    "– Какой номер РУ у Пардус-Р?\n\n"
    "Команды:\n"
    "/device — выбрать или сменить аппарат\n"
    "/help — эта справка\n\n"
    "Ответы основаны на документации, в конце указаны источники. "
    "Бот не ставит диагнозов и не заменяет врача-рентгенолога."
)


def _app(ctx: ContextTypes.DEFAULT_TYPE) -> App:
    return ctx.application.bot_data["app"]


def _is_admin(ctx: ContextTypes.DEFAULT_TYPE, update: Update) -> bool:
    return str(update.effective_user.id) in _app(ctx).settings.telegram_admin_ids


def _split(text: str) -> list:
    parts = []
    while len(text) > TG_LIMIT:
        cut = text.rfind("\n", 0, TG_LIMIT)
        cut = cut if cut > TG_LIMIT // 2 else TG_LIMIT
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    return parts + [text]


async def _reply(update: Update, text: str, markup=None) -> None:
    chunks = _split(text)
    for i, part in enumerate(chunks):
        await update.effective_message.reply_text(part, reply_markup=markup if i == len(chunks) - 1 else None)


# ── команды ──

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(START_TEXT, reply_markup=DEVICE_KEYBOARD)


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def device_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cur = ctx.user_data.get("device")
    note = f"Сейчас выбран: {DEVICE_NAMES[cur]}.\n" if cur else ""
    await update.message.reply_text(note + "О каком аппарате будут вопросы?", reply_markup=DEVICE_KEYBOARD)


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(ctx, update):
        return
    app = _app(ctx)
    s = app.storage.stats()
    dev = ", ".join(f"{DEVICE_NAMES.get(k, k)}: {v}" for k, v in s["by_device"].items()) or "—"
    ch = ", ".join(f"{k}: {v}" for k, v in s["by_channel"].items()) or "—"
    await update.message.reply_text(
        f"Фрагментов в базе: {len(app.index.chunks)} (индекс {app.index.version})\n"
        f"Модель: {app.settings.model_name}\n\n"
        f"Запросов: {s['total']} от {s['users']} пользователей\n"
        f"Из кеша: {s['from_cache']}, ошибок: {s['errors']}\n"
        f"Среднее время ответа: {s['avg_ms']} мс\n"
        f"По аппаратам: {dev}\nПо каналам: {ch}\n"
        f"Записей в кеше: {s['cache_size']}"
    )


async def logs_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(ctx, update):
        return
    data = _app(ctx).storage.export_csv()
    name = f"pardus_logs_{datetime.now():%Y%m%d_%H%M}.csv"
    await update.message.reply_document(document=data, filename=name, caption="Журнал запросов (CSV, разделитель «;»)")


async def reindex_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(ctx, update):
        return
    # Индекс собирает только `python -m scripts.build_index` на сервере; здесь — перечитать его с диска.
    try:
        idx = await asyncio.to_thread(reload_index, _app(ctx))
    except Exception as e:  # noqa: BLE001
        log.exception("reload index failed")
        await update.message.reply_text(f"Ошибка загрузки индекса: {type(e).__name__}")
        return
    await update.message.reply_text(
        f"Индекс перечитан: {len(idx.chunks)} фрагментов, {idx.status}. Кеш ответов сброшен.\n"
        "Процесс API перечитает индекс после перезапуска: sudo systemctl restart pardus-api")


# ── вопросы ──

async def _answer(update: Update, ctx: ContextTypes.DEFAULT_TYPE, question: str, forced: str | None = None) -> None:
    app = _app(ctx)
    user = update.effective_user
    await update.effective_chat.send_action(ChatAction.TYPING)

    ans: Answer = await asyncio.to_thread(
        app.assistant.answer, question, ctx.user_data.get("device"), forced
    )

    if ans.needs_device:
        ctx.user_data["pending"] = question
        await _reply(update, ans.text, DEVICE_KEYBOARD)
        return

    if ans.device in (PARDUS_R, PARDUS_U, BOTH):
        ctx.user_data["device"] = ans.device

    await _reply(update, format_plain(ans))
    app.storage.log(
        channel="telegram", question=question, user_id=str(user.id), username=user.username or "",
        device=ans.device, answer=ans.text, sources=[s.label() for s in ans.sources],
        from_cache=ans.from_cache, response_ms=ans.response_ms, error=ans.error, warning=ans.warning,
    )


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if text:
        await _answer(update, ctx, text)


async def on_device_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    device = q.data.split(":", 1)[1]
    if device not in (PARDUS_R, PARDUS_U, BOTH, COMMON):
        return
    ctx.user_data["device"] = device
    await q.edit_message_reply_markup(reply_markup=None)
    pending = ctx.user_data.pop("pending", None)
    if pending:
        await _answer(update, ctx, pending, forced=device)
    else:
        await q.message.reply_text(f"Выбран аппарат: {DEVICE_NAMES[device]}. Задайте вопрос.")


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Ошибка обработки обновления", exc_info=ctx.error)


async def _post_init(application: Application) -> None:
    await application.bot.delete_webhook(drop_pending_updates=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = get_settings()
    if not settings.telegram_bot_token:
        raise SystemExit("Не задан TELEGRAM_BOT_TOKEN")
    app = create_app(settings)

    application = Application.builder().token(settings.telegram_bot_token).post_init(_post_init).build()
    application.bot_data["app"] = app
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("device", device_cmd))
    application.add_handler(CommandHandler("stats", stats_cmd))
    application.add_handler(CommandHandler("logs", logs_cmd))
    application.add_handler(CommandHandler("reindex", reindex_cmd))
    application.add_handler(CallbackQueryHandler(on_device_button, pattern=r"^dev:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    application.add_error_handler(on_error)
    log.info("Бот запущен")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
