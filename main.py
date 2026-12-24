"""
Telegram-бот «Список дел» с напоминаниями.

Режим работы : WEBHOOK (aiogram 3.4.1 + aiohttp) — готов к деплою на Railway.
Хранилище    : SQLite (aiosqlite), путь из env DATABASE_PATH (по умолчанию ./bot.db).
Напоминания  : фоновая asyncio-задача, опрашивает БД каждые 10 секунд.
Время        : хранится в UTC в ISO-формате (YYYY-MM-DDTHH:MM:SS+00:00).
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import re
import signal
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramUnauthorizedError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from aiogram.utils.text_decorations import html_decoration
from dotenv import load_dotenv

# --------------------------------------------------------------------------- #
#  Конфигурация
# --------------------------------------------------------------------------- #

load_dotenv()

BOT_TOKEN: str = (os.getenv("BOT_TOKEN") or "").strip()
WEBHOOK_SECRET: str = (os.getenv("WEBHOOK_SECRET") or "").strip()
RAILWAY_PUBLIC_DOMAIN: str = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
DATABASE_PATH: str = (os.getenv("DATABASE_PATH") or "./bot.db").strip()

try:
    PORT: int = int((os.getenv("PORT") or "8080").strip())
except ValueError:
    PORT = 8080

# Railway иногда подставляет домен уже со схемой — нормализуем.
if RAILWAY_PUBLIC_DOMAIN.startswith(("http://", "https://")):
    RAILWAY_PUBLIC_DOMAIN = RAILWAY_PUBLIC_DOMAIN.split("://", 1)[1]
RAILWAY_PUBLIC_DOMAIN = RAILWAY_PUBLIC_DOMAIN.rstrip("/")

WEBHOOK_PATH = "/telegram/webhook"
HEALTH_PATH = "/healthz"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"

# В aiogram 3.4.1 нет Update.ALL_TYPES (появился в 3.5), поэтому собираем все типы сами.
ALLOWED_UPDATES: list[str] = [
    name
    for name in Update.model_fields
    if name != "update_id"
]

REMINDER_CHECK_INTERVAL = 10  # секунд
MAX_TASK_TEXT = 500           # максимум символов в тексте задачи
MAX_TASKS_SHOWN = 100         # максимум задач, показываемых в /list

# Часовой пояс для ввода/отображения времени (UTC+3). В БД время всегда хранится в UTC.
USER_TZ = timezone(timedelta(hours=3))

MIN_OFFSET_SECONDS = 1
MAX_OFFSET_SECONDS = 365 * 24 * 3600  # год — разумный максимум

HELP_TEXT = (
    "❓ <b>Помощь</b>\n\n"
    "<b>Команды</b>\n"
    "/start — меню\n"
    "/add &lt;текст&gt; — добавить задачу\n"
    "/list — список задач\n"
    "/done &lt;номер&gt; — отметить выполненной\n"
    "/undone &lt;номер&gt; — вернуть в работу\n"
    "/del &lt;номер&gt; — удалить задачу\n"
    "/remind &lt;номер&gt; &lt;время&gt; — поставить напоминание\n"
    "/cancel — отменить текущее действие\n"
    "/help — эта справка\n\n"
    "<b>Форматы времени для /remind</b>\n"
    "• <code>30s</code> — через 30 секунд\n"
    "• <code>5m</code>, <code>10m</code> — через 5 / 10 минут\n"
    "• <code>1h</code>, <code>2h</code> — через 1 / 2 часа\n"
    "• <code>1d</code> — через сутки\n"
    "• <code>через 5 минут</code> — текстом\n"
    "• <code>в 15:30</code> — сегодня или завтра в это время\n\n"
    "Время вводится и показывается по московскому времени (UTC+3)."
)


class UserTzFormatter(logging.Formatter):
    """Формат логов с локальным временем (UTC+3)."""

    def formatTime(self, record: logging.LogRecord, datefmt: Optional[str] = None) -> str:  # noqa: N802
        return datetime.fromtimestamp(record.created, USER_TZ).strftime(datefmt or "%Y-%m-%d %H:%M:%S")


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(
        UserTzFormatter(fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
logging.getLogger("aiogram").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

log = logging.getLogger("taskbot")

# --------------------------------------------------------------------------- #
#  Утилиты: время
# --------------------------------------------------------------------------- #


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    """Текущее UTC-время в фиксированном ISO-формате (сортируемо как строки)."""
    return utc_now().replace(microsecond=0).isoformat()


def dt_to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_local(dt: datetime, with_time: bool = True) -> str:
    local = dt.astimezone(USER_TZ)
    return local.strftime("%d.%m.%Y %H:%M") if with_time else local.strftime("%d.%m.%Y")


# Алиасы единиц измерения → секунды. Разбор идёт по токенам «число + единица».
_UNIT_SECONDS_LOWER: dict[str, int] = {}
for _aliases, _seconds in [
    (("s", "sec", "secs", "second", "seconds", "сек", "секунда", "секунду", "секунды", "секунд"), 1),
    (("m", "min", "mins", "minute", "minutes", "мин", "минута", "минуту", "минуты", "минут"), 60),
    (("h", "hour", "hours", "ч", "час", "часа", "часов"), 3600),
    (("d", "day", "days", "д", "дн", "день", "дня", "дней", "сутки", "суток"), 86400),
    (("w", "week", "weeks", "н", "нед", "неделя", "недели", "недель", "неделю"), 604800),
    (("month", "months", "месяц", "месяца", "месяцев"), 30 * 86400),
    (("y", "year", "years", "год", "года", "лет"), 365 * 86400),
]:
    for _alias in _aliases:
        _UNIT_SECONDS_LOWER[_alias] = _seconds

_DELTA_COLON_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_TIME_ONLY_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")
_TIME_WITH_PREFIX_RE = re.compile(r"(?:^|\s|в|at)\s*(\d{1,2})[:.](\d{2})$")


def parse_delay(token: str) -> Optional[timedelta]:
    """Разбирает «30s», «5m», «10m», «1h», «2h», «1d», «1h30m», «00:05:30»."""
    token = token.strip().lower()
    if not token or token.startswith("-"):
        return None

    colon = _DELTA_COLON_RE.match(token)
    if colon:
        hours, minutes, seconds = int(colon.group(1)), int(colon.group(2)), int(colon.group(3) or 0)
        if minutes >= 60 or seconds >= 60:
            return None
        total = hours * 3600 + minutes * 60 + seconds
        return timedelta(seconds=total) if total > 0 else None

    parts = re.findall(r"[a-zа-я]+|\d+", token, flags=re.IGNORECASE)
    if not parts or len(parts) % 2 != 0:
        return None

    total = 0
    for i in range(0, len(parts), 2):
        number_str = parts[i]
        unit_str = parts[i + 1].lower()
        if not number_str.isdigit():
            return None
        unit_seconds = _UNIT_SECONDS_LOWER.get(unit_str)
        if unit_seconds is None:
            return None
        total += int(number_str) * unit_seconds

    return timedelta(seconds=total) if total > 0 else None


# «час», «минуту», «неделю» и т.п. без числа → это 1 единица.
_SINGLE_UNITS = {
    "секунду": 1, "сек": 1, "second": 1, "sec": 1,
    "минуту": 60, "минута": 60, "minute": 60, "min": 60,
    "час": 3600, "hour": 3600,
    "день": 86400, "сутки": 86400, "day": 86400,
    "неделю": 604800, "неделя": 604800, "week": 604800,
    "месяц": 30 * 86400, "month": 30 * 86400,
    "год": 365 * 86400, "year": 365 * 86400,
}


def parse_delay_text(token: str) -> Optional[timedelta]:
    """Как parse_delay, но понимает и «час», «неделю», «30 минут», «5 мин.»."""
    token = token.strip().lower().replace("ё", "е")
    token = token.strip(" .!")
    if not token:
        return None
    token = re.sub(r"\s+", " ", token)
    direct = parse_delay(token)
    if direct is not None:
        return direct
    # «30 минут», «5 мин.», «два часа» (два числом не пишем — только цифрами)
    compact = token.replace(" ", "")
    direct = parse_delay(compact)
    if direct is not None:
        return direct
    unit_seconds = _SINGLE_UNITS.get(token)
    if unit_seconds:
        return timedelta(seconds=unit_seconds)
    return None


def parse_time_of_day(token: str, now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """«15:30» / «в 15:30» / «15.30» → ближайший момент в часовом поясе USER_TZ (в UTC)."""
    token = token.strip().lower()
    match = _TIME_ONLY_RE.match(token) or _TIME_WITH_PREFIX_RE.search(token)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None

    now_local = (now_utc or utc_now()).astimezone(USER_TZ)
    target = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_local:
        target += timedelta(days=1)  # время уже прошло — ставим на завтра
    return target.astimezone(timezone.utc)


def parse_remind_time(raw: str, now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """
    Единый разбор форматов /remind:
      • 30s, 5m, 10m, 1h, 2h, 1d, 1h30m, 00:10:00 — относительно текущего момента
      • «через 5 минут», «через час» — относительно текущего момента
      • «в 15:30» — сегодня/завтра в 15:30 (часовой пояс USER_TZ)
    Возвращает момент в UTC или None, если формат не распознан.
    """
    text = " ".join((raw or "").replace("ё", "е").lower().split())
    if not text:
        return None
    now = now_utc or utc_now()

    # 1) «через 5 минут» / «через час» / «in 5 minutes»
    m = re.match(r"^(?:через|in)\s+(.+)$", text)
    if m:
        delta = parse_delay_text(m.group(1))
        if delta is not None:
            return now + delta
        return None

    # 2) «в 15:30» / «at 15:30» / «15:30»
    m = re.match(r"^(?:в|at)\s*(\d{1,2})[:.](\d{2})$", text) or _TIME_ONLY_RE.match(text)
    if m:
        return parse_time_of_day(text, now)

    # 3) «30s», «5m», «1h30m», «00:05:30», «час», «неделю»
    delta = parse_delay_text(text)
    if delta is not None:
        if delta.total_seconds() < MIN_OFFSET_SECONDS or delta.total_seconds() > MAX_OFFSET_SECONDS:
            return None
        return now + delta

    # 4) голое число — считаем минутами («5» → через 5 минут)
    if text.isdigit():
        minutes = int(text)
        if 1 <= minutes <= 60 * 24 * 30:
            return now + timedelta(minutes=minutes)
    return None


def humanize_delta(target: datetime, now_utc: Optional[datetime] = None) -> str:
    seconds = max(0, int((target - (now_utc or utc_now())).total_seconds()))
    if seconds < 60:
        return f"{seconds} сек."
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин."
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч. {minutes % 60} мин." if minutes % 60 else f"{hours} ч."
    days = hours // 24
    return f"{days} дн." if hours % 24 == 0 else f"{days} дн. {hours % 24} ч."


# --------------------------------------------------------------------------- #
#  Утилиты: прочее
# --------------------------------------------------------------------------- #

_NUMBER_EMOJI = ["1\ufe0f\u20e3", "2\ufe0f\u20e3", "3\ufe0f\u20e3", "4\ufe0f\u20e3", "5\ufe0f\u20e3"]


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def render_text(template: str, **kwargs: Any) -> str:
    """Подставляет HTML-экранированные значения в шаблон."""
    return template.format(**{key: esc(value) for key, value in kwargs.items()})


def _is_safe_uri(url: str) -> bool:
    return url.startswith(("https://", "http://", "tg://"))


def build_keyboard(rows: list[list[dict]]) -> Optional[InlineKeyboardMarkup]:
    """Собирает inline-клавиатуру из списка рядов; кнопки без валидного url/callback_data пропускаются."""
    markup_rows: list[list[InlineKeyboardButton]] = []
    for row in rows:
        buttons: list[InlineKeyboardButton] = []
        for item in row:
            text = item.get("text")
            if not text:
                continue
            url = item.get("url")
            data = item.get("callback_data")
            if url:
                if _is_safe_uri(url):
                    buttons.append(InlineKeyboardButton(text=text, url=url))
            elif data is not None and 1 <= len(data.encode("utf-8")) <= 64:
                buttons.append(InlineKeyboardButton(text=text, callback_data=data))
        if buttons:
            markup_rows.append(buttons)
    return InlineKeyboardMarkup(inline_keyboard=markup_rows) if markup_rows else None


def _is_html_parse_error(exc: TelegramBadRequest) -> bool:
    message = str(exc).lower()
    return "can't parse entities" in message or "can't find end of the entity" in message


def _plain_html(text: str) -> str:
    """Безопасная версия текста: все пользовательские «<» и «&» экранированы."""
    if not _has_broken_html(text):
        return text
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _has_broken_html(text: str) -> bool:
    try:
        html_decoration.unparse(text, [])
    except Exception:  # noqa: BLE001
        return True
    return False


async def answer(
    message: Message,
    text: str,
    *,
    keyboard: Optional[list[list[dict]]] = None,
) -> Message:
    """Ответ в чат с HTML-разметкой и (опционально) inline-клавиатурой."""
    kwargs: dict[str, Any] = {"parse_mode": ParseMode.HTML}
    markup = build_keyboard(keyboard) if keyboard else None
    if markup is not None:
        kwargs["reply_markup"] = markup
    try:
        return await message.answer(text, **kwargs)
    except TelegramBadRequest as exc:
        if not _is_html_parse_error(exc):
            raise
        log.warning("Telegram не разобрал HTML, отправляю с экранированием: %s", exc)
        kwargs["parse_mode"] = None
        return await message.answer(_plain_html(text), **kwargs)


async def answer_callback(callback: CallbackQuery, text: Optional[str] = None, *, alert: bool = False) -> None:
    """Подтверждение нажатия inline-кнопки (ошибки Telegram не роняют обработку)."""
    with contextlib.suppress(TelegramAPIError):
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=alert)


async def send_html(
    bot: Bot,
    chat_id: int,
    text: str,
    *,
    keyboard: Optional[list[list[dict]]] = None,
) -> bool:
    kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": ParseMode.HTML}
    markup = build_keyboard(keyboard) if keyboard else None
    if markup is not None:
        kwargs["reply_markup"] = markup
    try:
        await bot.send_message(**kwargs)
        return True
    except TelegramBadRequest as exc:
        if not _is_html_parse_error(exc):
            log.warning("Не удалось отправить сообщение в чат %s: %s", chat_id, exc)
            return False
        log.warning("Telegram отклонил HTML в чат %s: %s — повторяю без разметки", chat_id, exc)
        kwargs["text"] = _plain_html(text)
        try:
            await bot.send_message(**kwargs)
            return True
        except TelegramAPIError as exc2:
            log.warning("Не удалось отправить сообщение в чат %s: %s", chat_id, exc2)
            return False
    except TelegramAPIError as exc:
        log.warning("Не удалось отправить сообщение в чат %s: %s", chat_id, exc)
        return False


# --------------------------------------------------------------------------- #
#  База данных (SQLite через aiosqlite)
# --------------------------------------------------------------------------- #

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    first_name TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    text       TEXT NOT NULL,
    deadline   TEXT,
    remind_at  TEXT,
    is_done    INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, is_done, id);
CREATE INDEX IF NOT EXISTS idx_tasks_remind ON tasks(remind_at);
"""


def db_path() -> str:
    return DATABASE_PATH or "./bot.db"


async def init_db() -> None:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    async with aiosqlite.connect(path) as conn:
        await conn.executescript(SCHEMA_SQL)
        await conn.commit()
    log.info("SQLite готова: %s", path)


async def upsert_user(user_id: int, username: Optional[str], first_name: Optional[str]) -> None:
    async with aiosqlite.connect(db_path()) as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
            """,
            (user_id, username, first_name),
        )
        await conn.commit()


async def add_task(user_id: int, text: str, deadline: Optional[str] = None) -> int:
    async with aiosqlite.connect(db_path()) as conn:
        cursor = await conn.execute(
            "INSERT INTO tasks (user_id, text, deadline) VALUES (?, ?, ?)",
            (user_id, text, deadline),
        )
        await conn.commit()
        new_id = int(cursor.lastrowid)
        await cursor.close()
    return new_id


async def get_task(task_id: int, user_id: int) -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(db_path()) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        )
        row = await cursor.fetchone()
        await cursor.close()
    return dict(row) if row else None


async def get_tasks(user_id: int) -> list[dict[str, Any]]:
    """Активные задачи сверху, затем выполненные (порядок внутри группы — по id)."""
    async with aiosqlite.connect(db_path()) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE user_id = ?
            ORDER BY is_done ASC, id ASC
            LIMIT {MAX_TASKS_SHOWN}
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [dict(row) for row in rows]


async def mark_done(task_id: int, user_id: int, done: bool) -> bool:
    async with aiosqlite.connect(db_path()) as conn:
        cursor = await conn.execute(
            """
            UPDATE tasks
               SET is_done = ?,
                   remind_at = CASE WHEN ? = 1 THEN NULL ELSE remind_at END
             WHERE id = ? AND user_id = ? AND is_done != ?
            """,
            (1 if done else 0, 1 if done else 0, task_id, user_id, 1 if done else 0),
        )
        await conn.commit()
        changed = cursor.rowcount > 0
        await cursor.close()
    return changed


async def delete_task(task_id: int, user_id: int) -> bool:
    async with aiosqlite.connect(db_path()) as conn:
        cursor = await conn.execute(
            "DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        )
        await conn.commit()
        deleted = cursor.rowcount > 0
        await cursor.close()
    return deleted


async def set_reminder(task_id: int, user_id: int, remind_at_iso: Optional[str]) -> bool:
    async with aiosqlite.connect(db_path()) as conn:
        cursor = await conn.execute(
            "UPDATE tasks SET remind_at = ? WHERE id = ? AND user_id = ?",
            (remind_at_iso, task_id, user_id),
        )
        await conn.commit()
        changed = cursor.rowcount > 0
        await cursor.close()
    return changed


async def fetch_due_reminders(now_iso_value: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(db_path()) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            """
            SELECT t.*, u.first_name AS user_first_name
              FROM tasks t
              LEFT JOIN users u ON u.user_id = t.user_id
             WHERE t.remind_at IS NOT NULL
               AND t.remind_at != ''
               AND t.remind_at <= ?
               AND t.is_done = 0
             ORDER BY t.remind_at ASC, t.id ASC
             LIMIT 50
            """,
            (now_iso_value,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [dict(row) for row in rows]


async def clear_reminders(task_ids: list[int]) -> None:
    if not task_ids:
        return
    placeholders = ",".join("?" for _ in task_ids)
    async with aiosqlite.connect(db_path()) as conn:
        await conn.execute(
            f"UPDATE tasks SET remind_at = NULL WHERE id IN ({placeholders})", task_ids
        )
        await conn.commit()


# --------------------------------------------------------------------------- #
#  FSM
# --------------------------------------------------------------------------- #


class AddTask(StatesGroup):
    waiting_text = State()


class AddReminder(StatesGroup):
    waiting_time = State()


# --------------------------------------------------------------------------- #
#  Тексты и клавиатуры
# --------------------------------------------------------------------------- #

MENU_KEYBOARD: list[list[dict]] = [
    [
        {"text": "➕ Добавить", "callback_data": "menu:add"},
        {"text": "📋 Список", "callback_data": "menu:list"},
        {"text": "❓ Помощь", "callback_data": "menu:help"},
    ]
]

HELP_KEYBOARD: list[list[dict]] = [
    [{"text": "➕ Добавить", "callback_data": "menu:add"}, {"text": "📋 Список", "callback_data": "menu:list"}],
    [{"text": "🏠 В меню", "callback_data": "menu:home"}],
]

ADD_KEYBOARD: list[list[dict]] = [
    [{"text": "❌ Отмена", "callback_data": "fsm:cancel"}]
]

REMIND_KEYBOARD: list[list[dict]] = [
    [{"text": "30s", "callback_data": "rt:30s"}, {"text": "5m", "callback_data": "rt:5m"},
     {"text": "10m", "callback_data": "rt:10m"}],
    [{"text": "1h", "callback_data": "rt:1h"}, {"text": "2h", "callback_data": "rt:2h"},
     {"text": "1d", "callback_data": "rt:1d"}],
    [{"text": "❌ Отмена", "callback_data": "fsm:cancel"}],
]

LIST_KEYBOARD: list[list[dict]] = [
    [{"text": "➕ Добавить", "callback_data": "menu:add"}, {"text": "🔄 Обновить", "callback_data": "menu:list"}],
    [{"text": "🏠 В меню", "callback_data": "menu:home"}],
]

HOME_KEYBOARD: list[list[dict]] = [
    [{"text": "🏠 В меню", "callback_data": "menu:home"}]
]


def start_text(first_name: str) -> str:
    return (
        f"👋 Привет, <b>{esc(first_name)}</b>!\n\n"
        "Я — бот «<b>Список дел</b>» с напоминаниями.\n"
        "Выбери действие в меню ниже или используй команды:\n\n"
        "<code>/add купить молоко</code> — добавить задачу\n"
        "<code>/list</code> — посмотреть список\n"
        "<code>/remind 1 5m</code> — напомнить о задаче №1 через 5 минут\n"
        "<code>/help</code> — вся справка"
    )


def task_line(number: int, task: dict[str, Any]) -> str:
    emoji = "✅" if task.get("is_done") else "⬜"
    text = esc(task.get("text", ""))
    if task.get("is_done"):
        text = f"<s>{text}</s>"
    line = f"{emoji} <b>{number}.</b> {text}"

    remind_dt = parse_iso(task.get("remind_at"))
    if remind_dt and not task.get("is_done"):
        line += f"\n     ⏰ Напоминание: {esc(fmt_local(remind_dt))} (через {esc(humanize_delta(remind_dt))})"
    deadline = task.get("deadline")
    if deadline:
        line += f"\n     📅 Дедлайн: {esc(deadline)}"
    return line


def render_list(tasks: list[dict[str, Any]]) -> tuple[str, list[list[dict]]]:
    """Возвращает (HTML-текст списка, inline-клавиатура с кнопками действий)."""
    lines: list[str] = [
        "📋 <b>Твои задачи</b>",
        "⬜ — активные, ✅ — выполненные.\n"
        "Номера ниже — это номера для /done, /del и /remind.\n",
    ]
    rows: list[list[dict]] = LIST_KEYBOARD
    for number, task in enumerate(tasks, start=1):
        lines.append(task_line(number, task))

    active = [t for t in tasks if not t.get("is_done")]
    if active:
        lines.append(f"\n<b>Быстрые действия с активными ({len(active)}):</b>")
        action_rows: list[list[dict]] = []
        for number, task in enumerate(tasks, start=1):
            if task.get("is_done"):
                continue
            short = str(task.get("text", ""))
            if len(short) > 24:
                short = short[:23] + "…"
            emoji = _NUMBER_EMOJI[number - 1] if number <= len(_NUMBER_EMOJI) else f"{number}."
            action_rows.append([
                {"text": f"✅ {emoji} {short}", "callback_data": f"done:{task['id']}:{number}"},
                {"text": "⏰", "callback_data": f"remind:{task['id']}:{number}"},
                {"text": "🗑", "callback_data": f"del:{task['id']}:{number}"},
            ])
        # В клавиатуре не больше 24 кнопок: максимум 7 задач с кнопками действий + навигация.
        rows = action_rows[:7] + LIST_KEYBOARD
    return "\n".join(lines), rows


async def task_number_for(user_id: int, task_id: int) -> int:
    """Номер задачи в списке /list (для подсказки «/remind <номер>»)."""
    tasks = await get_tasks(user_id)
    for number, task in enumerate(tasks, start=1):
        if int(task["id"]) == task_id:
            return number
    return 0


async def show_tasks(target: Message) -> None:
    tasks = await get_tasks(target.from_user.id)
    if not tasks:
        await answer(
            target,
            "📋 <b>Список задач пуст.</b>\n\nНажми «➕ Добавить» или отправь:\n"
            "<code>/add купить молоко</code>",
            keyboard=MENU_KEYBOARD,
        )
        return
    text, keyboard = render_list(tasks)
    await answer(target, text, keyboard=keyboard)


# --------------------------------------------------------------------------- #
#  Хэндлеры: базовые команды
# --------------------------------------------------------------------------- #

router = Router()


async def ensure_user(message: Message) -> None:
    user = message.from_user
    if user is not None:
        await upsert_user(user.id, user.username, user.first_name)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await ensure_user(message)
    first_name = message.from_user.first_name if message.from_user else "друг"
    await answer(message, start_text(first_name), keyboard=MENU_KEYBOARD)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await ensure_user(message)
    await answer(message, HELP_TEXT, keyboard=HELP_KEYBOARD)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    current = await state.get_state()
    await state.clear()
    if current is None:
        await answer(message, "ℹ️ Сейчас нечего отменять.", keyboard=MENU_KEYBOARD)
        return
    await answer(message, "❌ Действие отменено. Возвращайся в меню 👇", keyboard=MENU_KEYBOARD)


@router.message(Command("list"))
async def cmd_list(message: Message) -> None:
    await ensure_user(message)
    await show_tasks(message)


# ---- /add ----


@router.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject, state: FSMContext) -> None:
    await ensure_user(message)
    raw = (command.args or "").strip()
    if raw:
        text, deadline = raw, None
        # Поддержка формата: /add купить молоко | 2026-01-01
        if "|" in raw:
            left, right = raw.split("|", 1)
            if left.strip() and right.strip():
                text, deadline = left.strip(), right.strip()[:64]
        if len(text) > MAX_TASK_TEXT:
            await answer(
                message,
                f"⚠️ Текст слишком длинный ({len(text)} симв.). Максимум {MAX_TASK_TEXT} символов — сократи и отправь снова.",
                keyboard=MENU_KEYBOARD,
            )
            return
        if deadline:
            await answer(
                message,
                f"📅 Дедлайн: <b>{esc(deadline)}</b>\n"
                "Дедлайн сохраняется справочно (напоминание ставится командой /remind).",
            )
        task_id = await add_task(message.from_user.id, text, deadline)
        number = await task_number_for(message.from_user.id, task_id)
        await answer(
            message,
            f"✅ Задача #{task_id} добавлена:\n<b>{esc(text)}</b>\n\n"
            f"⏰ Поставить напоминание: <code>/remind {number} 5m</code>",
            keyboard=MENU_KEYBOARD,
        )
        return

    await state.set_state(AddTask.waiting_text)
    await answer(
        message,
        "✏️ <b>Добавляем задачу</b>\n\nОтправь текст задачи одним сообщением.\n"
        "Например: <i>купить молоко</i>\n\nДля отмены — /cancel",
        keyboard=ADD_KEYBOARD,
    )


@router.message(AddTask.waiting_text)
async def process_add_text(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text:
        await answer(
            message,
            "⚠️ Текст задачи не может быть пустым.\nОтправь текст задачи или нажми «❌ Отмена».",
            keyboard=ADD_KEYBOARD,
        )
        return
    if len(text) > MAX_TASK_TEXT:
        await answer(
            message,
            f"⚠️ Текст слишком длинный ({len(text)} симв.). Максимум {MAX_TASK_TEXT} символов. Сократи и отправь снова.",
            keyboard=ADD_KEYBOARD,
        )
        return
    await ensure_user(message)
    task_id = await add_task(message.from_user.id, text)
    await state.clear()
    number = await task_number_for(message.from_user.id, task_id)
    await answer(
        message,
        f"✅ Задача #{task_id} добавлена:\n<b>{esc(text)}</b>\n\n"
        f"⏰ Поставить напоминание: <code>/remind {number} 5m</code>",
        keyboard=MENU_KEYBOARD,
    )


# ---- /done, /undone ----


def parse_number(args: Optional[str]) -> Optional[int]:
    if not args:
        return None
    word = args.strip().split()[0]
    if word.isdigit():
        number = int(word)
        return number if number > 0 else None
    return None


@router.message(Command("done"))
async def cmd_done(message: Message, command: CommandObject) -> None:
    await ensure_user(message)
    number = parse_number(command.args)
    if number is None:
        await answer(
            message,
            "ℹ️ Укажи номер задачи: <code>/done 1</code>\n"
            "Номера можно увидеть в /list.",
        )
        return
    tasks = await get_tasks(message.from_user.id)
    if number > len(tasks):
        await answer(
            message,
            f"⚠️ Задачи с номером <b>{number}</b> нет.\n"
            f"Открой /list — там {len(tasks)} задач(и) или нажми «➕ Добавить».",
            keyboard=MENU_KEYBOARD,
        )
        return
    task = tasks[number - 1]
    if task.get("is_done"):
        await answer(message, f"ℹ️ Задача <b>{number}</b> уже выполнена ✅", keyboard=MENU_KEYBOARD)
        return
    changed = await mark_done(int(task["id"]), message.from_user.id, True)
    if not changed:
        await answer(message, "⚠️ Не удалось изменить задачу — возможно, она уже удалена.", keyboard=MENU_KEYBOARD)
        return
    await answer(
        message,
        f"✅ Задача <b>{number}</b> выполнена: <s>{esc(task['text'])}</s>",
        keyboard=MENU_KEYBOARD,
    )


@router.message(Command("undone"))
async def cmd_undone(message: Message, command: CommandObject) -> None:
    await ensure_user(message)
    number = parse_number(command.args)
    if number is None:
        await answer(message, "ℹ️ Укажи номер задачи: <code>/undone 1</code>")
        return
    tasks = await get_tasks(message.from_user.id)
    if number > len(tasks):
        await answer(message, f"⚠️ Задачи с номером <b>{number}</b> нет. Открой /list.", keyboard=MENU_KEYBOARD)
        return
    task = tasks[number - 1]
    if not task.get("is_done"):
        await answer(message, f"ℹ️ Задача <b>{number}</b> и так активна ⬜", keyboard=MENU_KEYBOARD)
        return
    await mark_done(int(task["id"]), message.from_user.id, False)
    await answer(message, f"⬜ Задача <b>{number}</b> возвращена в работу.", keyboard=MENU_KEYBOARD)


# ---- /del ----


@router.message(Command("del"))
async def cmd_del(message: Message, command: CommandObject) -> None:
    await ensure_user(message)
    number = parse_number(command.args)
    if number is None:
        await answer(
            message,
            "ℹ️ Укажи номер задачи: <code>/del 1</code>\n"
            "Номера можно увидеть в /list. Удаление можно подтвердить кнопками в списке.",
        )
        return
    tasks = await get_tasks(message.from_user.id)
    if number > len(tasks):
        await answer(
            message,
            f"⚠️ Задачи с номером <b>{number}</b> нет. Открой /list — там {len(tasks)} задач(и).",
            keyboard=MENU_KEYBOARD,
        )
        return
    task = tasks[number - 1]
    task_id = int(task["id"])
    await answer(
        message,
        f"🗑 Удалить задачу <b>{number}</b>?\n\n<b>{esc(task['text'])}</b>",
        keyboard=[
            [
                {"text": "🗑 Да, удалить", "callback_data": f"del_yes:{task_id}:{number}"},
                {"text": "↩️ Отмена", "callback_data": "del_no"},
            ]
        ],
    )


# ---- /remind ----


def remind_format_error_text() -> str:
    return (
        "⚠️ <b>Не понял время</b> — не удалось разобрать его.\n\n"
        "Поддерживаемые форматы:\n"
        "• <code>30s</code>, <code>5m</code>, <code>10m</code>, <code>1h</code>, <code>2h</code>, <code>1d</code>\n"
        "• <code>через 5 минут</code>, <code>через час</code>\n"
        "• <code>в 15:30</code>"
    )


@router.message(Command("remind"))
async def cmd_remind(message: Message, command: CommandObject, state: FSMContext) -> None:
    await ensure_user(message)
    args = (command.args or "").strip()
    parts = args.split(maxsplit=1)
    if not parts or not parts[0].isdigit() or int(parts[0]) <= 0:
        await answer(
            message,
            "⏰ <b>Как поставить напоминание</b>\n\n"
            "Формат: <code>/remind &lt;номер&gt; &lt;время&gt;</code>\n"
            "Например: <code>/remind 1 10m</code>\n\n"
            "Номера задач смотри в /list.",
            keyboard=MENU_KEYBOARD,
        )
        return

    number = int(parts[0])
    time_raw = parts[1].strip() if len(parts) > 1 else ""

    tasks = await get_tasks(message.from_user.id)
    if number > len(tasks):
        await answer(
            message,
            f"⚠️ Задачи с номером <b>{number}</b> нет. Открой /list — там {len(tasks)} задач(и).",
            keyboard=MENU_KEYBOARD,
        )
        return
    task = tasks[number - 1]
    if task.get("is_done"):
        await answer(
            message,
            f"ℹ️ Задача <b>{number}</b> уже выполнена. Верни её в работу: <code>/undone {number}</code>",
            keyboard=MENU_KEYBOARD,
        )
        return

    if not time_raw:
        # Диалог: спрашиваем время, задача запоминается в FSM data.
        await state.set_state(AddReminder.waiting_time)
        await state.update_data(remind_task_id=int(task["id"]), remind_task_number=number)
        existing = parse_iso(task.get("remind_at"))
        note = f"\nТекущее напоминание: <b>{esc(fmt_local(existing))}</b>" if existing else ""
        await answer(
            message,
            f"⏰ Напоминание для задачи <b>{number}</b>: <i>{esc(task['text'])}</i>\n"
            f"{note}\n\n"
            "Выбери время кнопкой ниже или напиши:\n"
            "<code>30s</code>, <code>5m</code>, <code>10m</code>, <code>1h</code>, <code>2h</code>, "
            "<code>через 5 минут</code>, <code>в 15:30</code>",
            keyboard=REMIND_KEYBOARD,
        )
        return

    await apply_reminder(message, task, number, time_raw)


async def apply_reminder(message: Message, task: dict[str, Any], number: int, time_raw: str) -> bool:
    parsed = parse_remind_time(time_raw)
    if parsed is None:
        await answer(
            message,
            remind_format_error_text() + f"\n\nПример: <code>/remind {number} 10m</code>",
            keyboard=MENU_KEYBOARD,
        )
        return False

    await set_reminder(int(task["id"]), message.from_user.id, dt_to_iso(parsed))
    await answer(
        message,
        f"⏰ <b>Напоминание установлено</b>\n\n"
        f"Задача <b>{number}</b>: <i>{esc(task['text'])}</i>\n"
        f"Когда: <b>{esc(fmt_local(parsed))}</b> — через {esc(humanize_delta(parsed))}\n\n"
        "В нужный момент я пришлю сообщение — можно ничего не держать в голове 😉",
        keyboard=MENU_KEYBOARD,
    )
    return True


@router.message(AddReminder.waiting_time)
async def process_remind_time(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    data = await state.get_data()
    task_id = data.get("remind_task_id")
    number = int(data.get("remind_task_number") or 0)

    if not text:
        await answer(
            message,
            "⚠️ Отправь время текстом, например <code>5m</code> или <code>в 15:30</code>, или нажми кнопку.",
            keyboard=REMIND_KEYBOARD,
        )
        return

    task = await get_task(int(task_id), message.from_user.id) if task_id else None
    if task is None:
        await state.clear()
        await answer(message, "⚠️ Задача не найдена — возможно, она удалена. Открой /list.", keyboard=MENU_KEYBOARD)
        return

    parsed = parse_remind_time(text)
    if parsed is None:
        await answer(
            message,
            remind_format_error_text() + "\n\nПопробуй ещё раз или нажми «❌ Отмена».",
            keyboard=REMIND_KEYBOARD,
        )
        return

    await set_reminder(int(task["id"]), message.from_user.id, dt_to_iso(parsed))
    await state.clear()
    await answer(
        message,
        f"⏰ <b>Напоминание установлено</b>\n\n"
        f"Задача <b>{number}</b>: <i>{esc(task['text'])}</i>\n"
        f"Когда: <b>{esc(fmt_local(parsed))}</b> — через {esc(humanize_delta(parsed))}",
        keyboard=MENU_KEYBOARD,
    )


@router.message()
async def fallback_message(message: Message, state: FSMContext) -> None:
    """Любое остальное сообщение вне FSM — подсказка (без падения)."""
    current = await state.get_state()
    if current is not None:
        # Сообщение без текста (фото/стикер/голос) в FSM-шаге — ждём текст.
        keyboard = REMIND_KEYBOARD if current == AddReminder.waiting_time.state else ADD_KEYBOARD
        await answer(
            message,
            "⚠️ Нужен именно текст. Отправь сообщение с текстом или нажми «❌ Отмена».",
            keyboard=keyboard,
        )
        return
    await answer(
        message,
        "🤔 Не знаю такую команду.\n\n"
        "Нажми /start — откроется меню, или /help — вся справка.",
        keyboard=MENU_KEYBOARD,
    )


# --------------------------------------------------------------------------- #
#  Хэндлеры: inline-кнопки
# --------------------------------------------------------------------------- #


@router.callback_query(F.data == "menu:home")
async def cb_menu_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    first_name = callback.from_user.first_name or "друг"
    if callback.message is not None:
        await callback.message.edit_text(
            start_text(first_name),
            parse_mode=ParseMode.HTML,
            reply_markup=build_keyboard(MENU_KEYBOARD),
        )
    await answer_callback(callback, "🏠 Главное меню")


@router.callback_query(F.data == "menu:help")
async def cb_menu_help(callback: CallbackQuery) -> None:
    if callback.message is not None:
        await callback.message.edit_text(
            HELP_TEXT,
            parse_mode=ParseMode.HTML,
            reply_markup=build_keyboard(HELP_KEYBOARD),
        )
    await answer_callback(callback, "❓ Справка")


@router.callback_query(F.data == "menu:list")
async def cb_menu_list(callback: CallbackQuery) -> None:
    await answer_callback(callback)
    if callback.message is None:
        return
    tasks = await get_tasks(callback.from_user.id)
    if not tasks:
        await callback.message.edit_text(
            "📋 <b>Список задач пуст.</b>\n\nНажми «➕ Добавить» или отправь:\n<code>/add купить молоко</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_keyboard(MENU_KEYBOARD),
        )
        return
    text, keyboard = render_list(tasks)
    # Если сообщение без текста (например, фото) — edit_text упадёт, тогда отправим новое.
    try:
        await callback.message.edit_text(
            text, parse_mode=ParseMode.HTML, reply_markup=build_keyboard(keyboard)
        )
    except TelegramAPIError:
        await answer(callback.message, text, keyboard=keyboard)


@router.callback_query(F.data == "menu:add")
async def cb_menu_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddTask.waiting_text)
    await answer_callback(callback, "✏️ Жду текст задачи")
    if callback.message is not None:
        await answer(
            callback.message,
            "✏️ <b>Добавляем задачу</b>\n\nОтправь текст задачи одним сообщением.\n"
            "Например: <i>купить молоко</i>\n\nДля отмены — /cancel",
            keyboard=ADD_KEYBOARD,
        )


@router.callback_query(F.data == "fsm:cancel")
async def cb_fsm_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    current = await state.get_state()
    await state.clear()
    await answer_callback(callback, "❌ Отменено")
    if callback.message is not None:
        message_text = "❌ Действие отменено. Возвращайся в меню 👇" if current else "ℹ️ Нечего отменять."
        await answer(callback.message, message_text, keyboard=MENU_KEYBOARD)


def parse_cb_payload(data: str) -> tuple[str, int, int] | None:
    """«done:12:3» → («done», 12, 3)."""
    parts = (data or "").split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return None
    return parts[0], int(parts[1]), int(parts[2])


@router.callback_query(F.data.startswith("done:"))
async def cb_task_done(callback: CallbackQuery) -> None:
    payload = parse_cb_payload(callback.data or "")
    if payload is None:
        await answer_callback(callback, "⚠️ Некорректная кнопка")
        return
    _, task_id, number = payload
    task = await get_task(task_id, callback.from_user.id)
    if task is None:
        await answer_callback(callback, "⚠️ Задача уже удалена")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return
    if task.get("is_done"):
        await answer_callback(callback, "ℹ️ Уже выполнено ✅")
        return
    changed = await mark_done(task_id, callback.from_user.id, True)
    if not changed:
        await answer_callback(callback, "⚠️ Не удалось изменить задачу")
        return
    await answer_callback(callback, f"✅ Задача {number} выполнена" if number else "✅ Задача выполнена")
    if callback.message is None:
        return
    if not (callback.message.text or "").startswith("📋 <b>Твои задачи</b>"):
        # Кнопка нажата из напоминания (или другого сообщения) — короткое подтверждение с «Отменить».
        with contextlib.suppress(TelegramAPIError):
            await callback.message.edit_text(
                f"✅ <b>Готово!</b> Задача выполнена: <s>{esc(task['text'])}</s>",
                parse_mode=ParseMode.HTML,
                reply_markup=build_keyboard([
                    [{"text": "↩️ Отменить", "callback_data": f"undone:{task_id}:0"}],
                    *HOME_KEYBOARD,
                ]),
            )
        return
    # Кнопка нажата в списке — обновляем список и даём кнопку «Отменить».
    tasks = await get_tasks(callback.from_user.id)
    if not tasks:
        await answer(callback.message, "📋 Список задач пуст.", keyboard=MENU_KEYBOARD)
        return
    text, keyboard = render_list(tasks)
    text += f"\n\n✅ Задача выполнена: <s>{esc(task['text'])}</s>"
    extra = [[{"text": "↩️ Отменить", "callback_data": f"undone:{task_id}:0"}]]
    with contextlib.suppress(TelegramAPIError):
        await callback.message.edit_text(
            text, parse_mode=ParseMode.HTML, reply_markup=build_keyboard(extra + keyboard)
        )


@router.callback_query(F.data.startswith("undone:"))
async def cb_task_undone(callback: CallbackQuery) -> None:
    payload = parse_cb_payload(callback.data or "")
    if payload is None:
        await answer_callback(callback, "⚠️ Некорректная кнопка")
        return
    _, task_id, _ = payload
    if not (callback.message is not None and (callback.message.text or "").startswith("📋 <b>Твои задачи</b>")):
        # «Отменить» нажато в сообщении-напоминании — вернём задачу и покажем короткое подтверждение.
        changed = await mark_done(task_id, callback.from_user.id, False)
        if not changed:
            await answer_callback(callback, "⚠️ Не удалось изменить задачу")
            return
        await answer_callback(callback, "↩️ Задача возвращена в работу")
        if callback.message is not None:
            with contextlib.suppress(TelegramAPIError):
                await callback.message.edit_text(
                    "↩️ Задача снова в работе. Список: /list", parse_mode=ParseMode.HTML,
                    reply_markup=build_keyboard(MENU_KEYBOARD),
                )
        return
    changed = await mark_done(task_id, callback.from_user.id, False)
    if not changed:
        await answer_callback(callback, "⚠️ Не удалось изменить задачу")
        return
    await answer_callback(callback, "↩️ Задача возвращена в работу")
    await refresh_list_message(callback)


@router.callback_query(F.data.startswith("del_no"))
async def cb_del_no(callback: CallbackQuery) -> None:
    await answer_callback(callback, "↩️ Удаление отменено")
    if callback.message is not None and callback.message.text:
        await callback.message.edit_text(
            f"↩️ Удаление отменено — задача осталась на месте.\n\n{callback.message.text}",
            parse_mode=ParseMode.HTML,
        )


@router.callback_query(F.data.startswith("del_yes:"))
async def cb_del_yes(callback: CallbackQuery) -> None:
    payload = parse_cb_payload(callback.data or "")
    if payload is None:
        await answer_callback(callback, "⚠️ Некорректная кнопка")
        return
    _, task_id, number = payload
    task = await get_task(task_id, callback.from_user.id)
    if task is None:
        await answer_callback(callback, "⚠️ Задача уже удалена")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return
    deleted = await delete_task(task_id, callback.from_user.id)
    if not deleted:
        await answer_callback(callback, "⚠️ Не удалось удалить задачу")
        return
    await answer_callback(callback, f"🗑 Задача {number} удалена")
    if callback.message is not None:
        await answer(
            callback.message,
            f"🗑 Задача <b>{number}</b> удалена: <i>{esc(task['text'])}</i>",
            keyboard=MENU_KEYBOARD,
        )
        with contextlib.suppress(TelegramAPIError):
            await callback.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("del:"))
async def cb_del_ask(callback: CallbackQuery) -> None:
    payload = parse_cb_payload(callback.data or "")
    if payload is None:
        await answer_callback(callback, "⚠️ Некорректная кнопка")
        return
    _, task_id, number = payload
    task = await get_task(task_id, callback.from_user.id)
    if task is None:
        await answer_callback(callback, "⚠️ Задача уже удалена")
        return
    await answer_callback(callback)
    if callback.message is not None:
        await answer(
            callback.message,
            f"🗑 Удалить задачу <b>{number}</b>?\n\n<b>{esc(task['text'])}</b>",
            keyboard=[
                [
                    {"text": "🗑 Да, удалить", "callback_data": f"del_yes:{task_id}:{number}"},
                    {"text": "↩️ Отмена", "callback_data": "del_no"},
                ]
            ],
        )


@router.callback_query(F.data.startswith("remind:"))
async def cb_remind_ask(callback: CallbackQuery, state: FSMContext) -> None:
    payload = parse_cb_payload(callback.data or "")
    if payload is None:
        await answer_callback(callback, "⚠️ Некорректная кнопка")
        return
    _, task_id, number = payload
    task = await get_task(task_id, callback.from_user.id)
    if task is None:
        await answer_callback(callback, "⚠️ Задача уже удалена")
        return
    if task.get("is_done"):
        await answer_callback(callback, "ℹ️ Задача уже выполнена — верни её в работу", alert=True)
        return
    await state.set_state(AddReminder.waiting_time)
    await state.update_data(remind_task_id=task_id, remind_task_number=number)
    await answer_callback(callback, "⏰ Выбери время")
    if callback.message is not None:
        await answer(
            callback.message,
            f"⏰ Напоминание для задачи <b>{number}</b>: <i>{esc(task['text'])}</i>\n\n"
            "Выбери время кнопкой ниже или напиши:\n"
            "<code>30s</code>, <code>5m</code>, <code>10m</code>, <code>1h</code>, <code>2h</code>, "
            "<code>через 5 минут</code>, <code>в 15:30</code>",
            keyboard=REMIND_KEYBOARD,
        )


@router.callback_query(F.data.startswith("rt:"))
async def cb_remind_quick(callback: CallbackQuery, state: FSMContext) -> None:
    time_raw = (callback.data or "").split(":", 1)[1]
    data = await state.get_data()
    task_id = data.get("remind_task_id")
    number = int(data.get("remind_task_number") or 0)

    task = await get_task(int(task_id), callback.from_user.id) if task_id else None
    if task is None:
        await state.clear()
        await answer_callback(callback, "⚠️ Задача не найдена — открой /list", alert=True)
        return

    parsed = parse_remind_time(time_raw)
    if parsed is None:
        await answer_callback(callback, "⚠️ Не понял время")
        return
    await set_reminder(int(task["id"]), callback.from_user.id, dt_to_iso(parsed))
    await state.clear()
    await answer_callback(callback, f"⏰ Напомню в {fmt_local(parsed)}")
    if callback.message is not None:
        await answer(
            callback.message,
            f"⏰ <b>Напоминание установлено</b>\n\n"
            f"Задача <b>{number}</b>: <i>{esc(task['text'])}</i>\n"
            f"Когда: <b>{esc(fmt_local(parsed))}</b> — через {esc(humanize_delta(parsed))}",
            keyboard=MENU_KEYBOARD,
        )
        with contextlib.suppress(TelegramAPIError):
            await callback.message.edit_reply_markup(reply_markup=None)


async def refresh_list_message(callback: CallbackQuery) -> None:
    if callback.message is None:
        return
    tasks = await get_tasks(callback.from_user.id)
    if not tasks:
        text, keyboard = (
            "📋 <b>Список задач пуст.</b>\n\nНажми «➕ Добавить» или отправь:\n<code>/add купить молоко</code>",
            MENU_KEYBOARD,
        )
    else:
        text, keyboard = render_list(tasks)
    try:
        await callback.message.edit_text(
            text, parse_mode=ParseMode.HTML, reply_markup=build_keyboard(keyboard)
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("refresh_list_message: не удалось обновить сообщение: %s", exc)
    except TelegramAPIError as exc:
        log.debug("refresh_list_message: %s", exc)


# --------------------------------------------------------------------------- #
#  Фоновая задача: напоминания
# --------------------------------------------------------------------------- #


async def reminder_worker(bot: Bot, stop_event: asyncio.Event) -> None:
    log.info("⏰ Фоновая проверка напоминаний запущена (каждые %s сек.)", REMINDER_CHECK_INTERVAL)
    while not stop_event.is_set():
        try:
            await process_due_reminders(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — фоновый цикл не должен умирать
            log.exception("Ошибка в цикле напоминаний")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=REMINDER_CHECK_INTERVAL)
        except asyncio.TimeoutError:
            continue
    log.info("⏰ Фоновая проверка напоминаний остановлена")


async def process_due_reminders(bot: Bot) -> int:
    """Отправляет все наступившие напоминания и обнуляет remind_at. Возвращает число отправленных."""
    due = await fetch_due_reminders(now_iso())
    if not due:
        return 0

    sent_ids: list[int] = []
    for task in due:
        user_id = int(task["user_id"])
        first_name = task.get("user_first_name") or "друг"
        text_html = render_text(
            '⏰ <a href="tg://user?id={user_id}">{first_name}</a>, напоминаю: {text}',
            user_id=user_id,
            first_name=first_name,
            text=task.get("text", ""),
        )
        ok = await send_html(
            bot,
            user_id,
            text_html,
            keyboard=[
                [{"text": "✅ Выполнено", "callback_data": f"done:{task['id']}:0"}],
            ],
        )
        # Обнуляем remind_at в любом случае, чтобы не спамить каждые 10 секунд.
        sent_ids.append(int(task["id"]))
        log.info("Напоминание по задаче #%s для user %s: %s", task["id"], user_id, "отправлено" if ok else "не доставлено")

    await clear_reminders(sent_ids)
    return len(sent_ids)


# --------------------------------------------------------------------------- #
#  HTTP-сервер (aiohttp): webhook + healthcheck
# --------------------------------------------------------------------------- #


def build_web_app(bot: Bot, dispatcher: Dispatcher) -> web.Application:
    app = web.Application()

    async def healthz(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def telegram_webhook(request: web.Request) -> web.Response:
        received_secret = request.headers.get(SECRET_HEADER, "")
        if WEBHOOK_SECRET and received_secret != WEBHOOK_SECRET:
            log.warning("Webhook: неверный secret token (запрос отклонён)")
            return web.Response(status=403, text="Forbidden")

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            log.warning("Webhook: некорректный JSON")
            return web.Response(status=400, text="Bad Request")

        try:
            update = Update.model_validate(payload, context={"bot": bot})
            await dispatcher.feed_update(bot, update)
        except Exception:  # noqa: BLE001 — всегда отвечаем 200, чтобы Telegram не ретраил бесконечно
            log.exception("Webhook: ошибка обработки update")
        return web.Response(status=200, text="ok")

    app.router.add_get(HEALTH_PATH, healthz)
    app.router.add_get("/", healthz)
    app.router.add_post(WEBHOOK_PATH, telegram_webhook)
    return app


async def setup_webhook(bot: Bot) -> None:
    if not RAILWAY_PUBLIC_DOMAIN:
        log.warning(
            "⚠️ Переменная RAILWAY_PUBLIC_DOMAIN не задана — setWebhook не вызывается. "
            "Задай домен Railway (Generate Domain → переменная появится автоматически) и перезапусти сервис."
        )
        return
    webhook_url = f"https://{RAILWAY_PUBLIC_DOMAIN}{WEBHOOK_PATH}"
    try:
        await bot.set_webhook(
            url=webhook_url,
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=ALLOWED_UPDATES,
            drop_pending_updates=False,
        )
        log.info("✅ Webhook установлен: %s", webhook_url)
    except TelegramUnauthorizedError:
        log.error("❌ Telegram отклонил запрос: проверь BOT_TOKEN")
    except TelegramAPIError as exc:
        log.error("❌ Не удалось установить webhook %s: %s", webhook_url, exc)


async def configure_bot_ui(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="add", description="Добавить задачу"),
        BotCommand(command="list", description="Список задач"),
        BotCommand(command="done", description="Выполнить задачу по номеру"),
        BotCommand(command="del", description="Удалить задачу по номеру"),
        BotCommand(command="remind", description="Напоминание: /remind <номер> <время>"),
        BotCommand(command="cancel", description="Отменить действие"),
        BotCommand(command="help", description="Помощь"),
    ]
    with contextlib.suppress(TelegramAPIError):
        await bot.set_my_commands(commands)


# --------------------------------------------------------------------------- #
#  Точка входа
# --------------------------------------------------------------------------- #


async def on_startup(bot: Bot) -> None:
    await configure_bot_ui(bot)
    await setup_webhook(bot)


async def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    """SIGINT/SIGTERM (Railway шлёт SIGTERM при передеплое) → мягкая остановка."""
    loop = asyncio.get_running_loop()

    def _request_stop(signame: str) -> None:
        log.info("Получен сигнал %s — останавливаюсь", signame)
        stop_event.set()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_stop, name)
        except (NotImplementedError, RuntimeError):
            # Windows: add_signal_handler не поддерживается — используем signal.signal
            try:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop_event.set))
            except (ValueError, OSError):
                pass


async def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "❌ BOT_TOKEN не задан. Добавь переменную окружения BOT_TOKEN (токен от @BotFather) в .env или Railway Variables."
        )
    if not WEBHOOK_SECRET:
        log.warning("⚠️ WEBHOOK_SECRET не задан — заголовок webhook не проверяется. Рекомендуется задать.")
    db_dir = os.path.dirname(os.path.abspath(db_path())) or "."
    try:
        os.makedirs(db_dir, exist_ok=True)
        if not os.access(db_dir, os.W_OK):
            log.warning("⚠️ Каталог для БД недоступен для записи: %s", db_path())
    except OSError as exc:
        raise SystemExit(f"❌ Не могу создать каталог для БД {db_dir}: {exc}") from exc

    await init_db()

    session = AiohttpSession()
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    stop_event = asyncio.Event()
    await _install_signal_handlers(stop_event)
    worker = asyncio.create_task(reminder_worker(bot, stop_event), name="reminder-worker")

    app = build_web_app(bot, dispatcher)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    log.info("🌐 HTTP-сервер слушает 0.0.0.0:%s (healthcheck: %s, webhook: %s)", PORT, HEALTH_PATH, WEBHOOK_PATH)

    try:
        await on_startup(bot)
        await stop_event.wait()  # работаем, пока не придёт SIGINT / SIGTERM
    except asyncio.CancelledError:
        pass  # отмена задачи = штатная остановка
    finally:
        log.info("🛑 Остановка бота…")
        stop_event.set()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await runner.cleanup()
        await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Бот остановлен пользователем (Ctrl+C).")
