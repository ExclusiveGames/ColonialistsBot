import logging
import os
import re
import sqlite3
from datetime import datetime
from typing import List, Dict, Tuple, Optional

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    JobQueue,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)


LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger(__name__)


DB_PATH = os.path.join(os.path.dirname(__file__), "ratings.db")


# Русские названия месяцев в именительном падеже
MONTH_NAMES_RU: List[str] = [
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
]


def generate_period_title(now: datetime) -> str:
    """
    Генерирует заголовок периода в виде:
    "⭐ Месяц Год ⭐"
    Например: "⭐ Февраль 2026 ⭐".
    """
    month_name = MONTH_NAMES_RU[now.month - 1]
    sticker = "⭐"
    return f"{sticker} {month_name} {now.year} {sticker}"


_orig_scheduler_configuration = JobQueue.scheduler_configuration.fget


def _scheduler_configuration_pytz(self):
    """Патч JobQueue: всегда использовать pytz.UTC для APScheduler."""
    cfg = _orig_scheduler_configuration(self)
    try:
        import pytz

        cfg["timezone"] = pytz.UTC
    except ImportError:
        # Если pytz не установлен, оставляем поведение по умолчанию.
        # В этом случае ошибка APScheduler сохранится, и её придётся
        # решать установкой pytz.
        pass
    return cfg


JobQueue.scheduler_configuration = property(_scheduler_configuration_pytz)


# Временное хранилище для ввода результатов дня из меню
# Ключ — id пользователя, значение — id чата, где ждём текст с результатами
PENDING_ADD_DAY_INPUT: Dict[int, int] = {}

# Временное хранилище для выбора стикера месяца в группе
# Ключ — id пользователя, значение — id чата, где ждём эмодзи
PENDING_SET_MONTH_STICKER: Dict[int, int] = {}

# Временное хранилище для ввода данных правки игрока через меню
# Ключ — id пользователя, значение — id чата, где ждём данные
PENDING_SET_SCORE_INPUT: Dict[int, int] = {}

# Временное хранилище для создания прошедшего периода
# Ключ — id пользователя, значение — id чата, где ждём данные
PENDING_CREATE_PAST_PERIOD: Dict[int, int] = {}

# Временное хранилище для ввода результатов прошедшего периода
# Ключ — id пользователя, значение — tuple (chat_id, period_id)
PENDING_PAST_PERIOD_RESULTS: Dict[int, tuple[int, int]] = {}


def init_db() -> None:
    """Создать таблицы, если их ещё нет."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                year INTEGER
            )
            """
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS ratings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_id INTEGER NOT NULL,
                place INTEGER NOT NULL,
                player_name TEXT NOT NULL,
                score INTEGER NOT NULL,
                games INTEGER NOT NULL,
                UNIQUE(period_id, player_name),
                FOREIGN KEY (period_id) REFERENCES periods(id) ON DELETE CASCADE
            )
            """
        )

        # Таблица с темой (topic), куда публикуются итоговые сообщения по месяцам
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS rating_topics (
                chat_id INTEGER PRIMARY KEY,
                topic_id INTEGER NOT NULL
            )
            """
        )

        # Таблица с сообщениями по периодам (чтобы одно сообщение на месяц можно обновлять)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS period_messages (
                period_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                topic_id INTEGER,
                message_id INTEGER NOT NULL,
                FOREIGN KEY (period_id) REFERENCES periods(id) ON DELETE CASCADE
            )
            """
        )

        # Таблица, где храним все применения /add_day (для истории по дням)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS add_day_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                applied_by_user_id INTEGER,
                applied_by_username TEXT,
                FOREIGN KEY (period_id) REFERENCES periods(id) ON DELETE CASCADE
            )
            """
        )

        # Таблица с темой, в которой бот принимает команды (рабочая тема)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS control_topics (
                chat_id INTEGER PRIMARY KEY,
                topic_id INTEGER NOT NULL
            )
            """
        )

        # Миграция: добавляем колонку year в periods, если её ещё нет
        cur.execute("PRAGMA table_info(periods)")
        columns = [row[1] for row in cur.fetchall()]
        if "year" not in columns:
            cur.execute("ALTER TABLE periods ADD COLUMN year INTEGER")

        # Миграция: добавляем колонку event_date в add_day_events, если её ещё нет
        cur.execute("PRAGMA table_info(add_day_events)")
        add_day_columns = [row[1] for row in cur.fetchall()]
        if "event_date" not in add_day_columns:
            cur.execute("ALTER TABLE add_day_events ADD COLUMN event_date TEXT")

        conn.commit()
    finally:
        conn.close()


def parse_results_message(text: str) -> Tuple[str, List[Dict[str, int | str]]]:
    """
    Парсит сообщение с рейтингом вида:

    ❄️ Февраль ❄️
    ⭐️⭐️⭐️⭐️⭐️⭐️

    1 Эд - 2 (10)
      где 2 — количество выигранных дней,
          10 — суммарное количество выигранных игр за месяц.

    ⭐️⭐️⭐️⭐️⭐️⭐️
    """
    lines = [line.strip() for line in text.splitlines()]
    # Убираем пустые строки
    lines = [line for line in lines if line]

    if not lines:
        raise ValueError("Сообщение пустое.")

    # Первая непустая строка — заголовок периода
    title = lines[0]

    # Регэксп для строк с результатами
    pattern = re.compile(
        r"^\s*(\d+)\s+([^-]+)-\s*(\d+)\s*\((\d+)\)\s*$"
    )

    results: List[Dict[str, int | str]] = []
    for line in lines[1:]:
        if "⭐" in line:
            # Пропускаем декоративные строки
            continue

        m = pattern.match(line)
        if not m:
            # Игнорируем строки, которые не подходят под формат
            continue

        place = int(m.group(1))
        name = m.group(2).strip()
        days_won = int(m.group(3))
        games_won = int(m.group(4))

        results.append(
            {
                "place": place,
                "name": name,
                "days_won": days_won,
                "games_won": games_won,
            }
        )

    if not results:
        raise ValueError("Не удалось найти строки с результатами.")

    return title, results


def parse_day_results_message(text: str) -> List[Dict[str, int | str]]:
    """
    Парсит сообщение с результатами за ОДИН день, например:

    1 Эд - 3
    2 Влад - 1
    3 Вася - 0

    где число после дефиса — количество выигранных игр за этот день.
    """
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line]

    # Регэксп для строк с результатами за день.
    # Поддерживает вариант с символом * после числа побед:
    # 1 Эд - 2*
    pattern = re.compile(
        r"^\s*(\d+)\s+([^-]+)-\s*(\d+)\s*(\*)?\s*$"
    )

    results: List[Dict[str, int | str]] = []
    for line in lines:
        if "⭐" in line:
            # Пропускаем декоративные строки, если вдруг есть
            continue

        m = pattern.match(line)
        if not m:
            continue

        place = int(m.group(1))
        name = m.group(2).strip()
        games_today = int(m.group(3))
        has_star = m.group(4) == "*"

        results.append(
            {
                "place": place,
                "name": name,
                "games_today": games_today,
                "has_star": has_star,
            }
        )

    if not results:
        raise ValueError("Не удалось распознать строки с результатами за день.")

    return results


def save_period_results(
    chat_id: int, title: str, results: List[Dict[str, int | str]]
) -> None:
    """Сохранить результаты периода в базу."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()

        # Создаём новый период (используется только старой командой /parse_results)
        now = datetime.utcnow()
        cur.execute(
            "INSERT INTO periods (chat_id, title, created_at, year) VALUES (?, ?, ?, ?)",
            (chat_id, title, now.isoformat(), now.year),
        )
        period_id = cur.lastrowid

        # Сохраняем рейтинг
        for r in results:
            cur.execute(
                """
                INSERT INTO ratings (period_id, place, player_name, score, games)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    period_id,
                    int(r["place"]),
                    str(r["name"]),
                    int(r["days_won"]),
                    int(r["games_won"]),
                ),
            )

        conn.commit()
    finally:
        conn.close()


def get_last_period(chat_id: int) -> Optional[Dict[str, int | str]]:
    """Получить последний период для данного чата."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, title, created_at, year
            FROM periods
            WHERE chat_id = ?
            ORDER BY datetime(created_at) DESC
            LIMIT 1
            """,
            (chat_id,),
        )
        row = cur.fetchone()
        if not row:
            return None

        return {
            "id": row[0],
            "title": row[1],
            "created_at": row[2],
            "year": row[3],
        }
    finally:
        conn.close()


def get_or_create_current_period(chat_id: int) -> Dict[str, int | str]:
    """
    Получить текущий период для чата.
    Если периода нет или он относится к другому календарному месяцу,
    автоматически создаётся новый период с заголовком вида
    "⭐ Месяц Год ⭐".
    """
    now = datetime.utcnow()
    current_month = now.month
    current_year = now.year

    period = get_last_period(chat_id)
    if period is not None:
        try:
            created = datetime.fromisoformat(str(period["created_at"]))
            if created.year == current_year and created.month == current_month:
                return period
        except Exception:
            # Если не получилось распарсить дату — считаем, что период старый
            pass

    # Создаём новый период
    title = generate_period_title(now)

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO periods (chat_id, title, created_at, year) VALUES (?, ?, ?, ?)",
            (chat_id, title, now.isoformat(), current_year),
        )
        period_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    return {
        "id": period_id,
        "title": title,
        "created_at": now.isoformat(),
        "year": current_year,
    }


def create_period_for_date(chat_id: int, month: int, year: int, sticker: str = "⭐") -> Dict[str, int | str]:
    """
    Создать период для указанного месяца и года.
    
    Args:
        chat_id: ID чата
        month: Номер месяца (1-12)
        year: Год
        sticker: Эмодзи-стикер для заголовка (по умолчанию "⭐")
    
    Returns:
        Словарь с данными созданного периода
    """
    # Проверяем, не существует ли уже период для этого месяца и года
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, title, created_at, year
            FROM periods
            WHERE chat_id = ? AND year = ?
            ORDER BY datetime(created_at) DESC
            """,
            (chat_id, year),
        )
        periods = cur.fetchall()
        
        for period_row in periods:
            try:
                created = datetime.fromisoformat(str(period_row[2]))
                if created.year == year and created.month == month:
                    # Период уже существует
                    return {
                        "id": period_row[0],
                        "title": period_row[1],
                        "created_at": period_row[2],
                        "year": period_row[3],
                    }
            except Exception:
                continue
        
        # Создаём новый период
        target_date = datetime(year, month, 1)
        month_name = MONTH_NAMES_RU[month - 1]
        title = f"{sticker} {month_name} {year} {sticker}"
        
        cur.execute(
            "INSERT INTO periods (chat_id, title, created_at, year) VALUES (?, ?, ?, ?)",
            (chat_id, title, target_date.isoformat(), year),
        )
        period_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    
    return {
        "id": period_id,
        "title": title,
        "created_at": target_date.isoformat(),
        "year": year,
    }


def get_ratings_for_period(period_id: int) -> List[Dict[str, int | str]]:
    """Получить список результатов для заданного периода."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT player_name, score, games
            FROM ratings
            WHERE period_id = ?
            ORDER BY score DESC, games DESC, place ASC
            """,
            (period_id,),
        )
        rows = cur.fetchall()

        results: List[Dict[str, int | str]] = []
        for idx, row in enumerate(rows, start=1):
            name, score, games = row
            results.append(
                {
                    "place": idx,
                    "name": name,
                    # score = количество выигранных дней,
                    "days_won": score,
                    # games = суммарное количество выигранных игр за месяц.
                    "games_won": games,
                }
            )
        return results
    finally:
        conn.close()


def get_control_topic_id(chat_id: int) -> Optional[int]:
    """Получить id темы, в которой разрешено использовать команды бота (если настроено)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT topic_id FROM control_topics
            WHERE chat_id = ?
            """,
            (chat_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return int(row[0])
    finally:
        conn.close()


def format_ratings_table(period_title: str, ratings: List[Dict[str, int | str]]) -> str:
    """
    Сформировать компактный текст рейтинга, который хорошо читается на телефоне.

    Пример:
    🧠 Февраль 2026 🧠

    🏆 Имя — ⭐Дней / ⭐Игр за месяц
    1. Влад — 5 / 20
    """
    header_lines: List[str] = []
    header_lines.append(period_title)
    header_lines.append("")
    header_lines.append("🏆 Имя — ⭐Дней / ⭐Игр за месяц")
    header_lines.append("")

    rows: List[str] = []
    for r in ratings:
        place = int(r["place"])
        name = str(r["name"])
        days = int(r["days_won"])
        games = int(r["games_won"])

        rows.append(f"{place}. {name} — {days} / {games}")

    return "\n".join(header_lines + rows)


def _compute_day_winners_and_summary(
    period_title: str, day_results: List[Dict[str, int | str]]
) -> tuple[set[str], List[str]]:
    """
    На основе распарсенного списка результатов за день
    вычислить победителей и подготовить текстовый отчёт.
    """
    if not day_results:
        return set(), [
            f"Для периода *{period_title}* не найдено строк с результатами за день."
        ]

    # Находим максимальное количество выигранных игр за день
    max_games_today = max(int(r["games_today"]) for r in day_results)

    # Кандидаты на победу по количеству игр
    candidates = [
        r
        for r in day_results
        if int(r["games_today"]) == max_games_today and max_games_today > 0
    ]
    # Среди кандидатов смотрим, есть ли пометка *
    candidates_with_star = [r for r in candidates if r.get("has_star")]

    if candidates_with_star:
        # Если есть хотя бы один со звёздочкой — победителем дня считается(ются) только он(они)
        winner_names = {str(r["name"]) for r in candidates_with_star}
    else:
        # Иначе победители дня — все с максимальным количеством игр
        winner_names = {str(r["name"]) for r in candidates}

    lines = [
        f"Добавлены результаты за день в период *{period_title}*.",
        "",
        "Изменения по игрокам:",
    ]
    for r in day_results:
        games_today = int(r["games_today"])
        name = str(r["name"])
        is_day_winner = name in winner_names
        if is_day_winner:
            lines.append(
                f"- {name}: +1 выигранный день, +{games_today} выигранных игр"
            )
        else:
            lines.append(
                f"- {name}: +0 выигранных дней, +{games_today} выигранных игр"
            )

    return winner_names, lines


async def publish_period_summary(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, period_id: int
) -> None:
    """
    Обновить/создать одно итоговое сообщение за месяц в отдельной теме.
    В теме результатов всегда остаётся только сообщение текущего месяца.
    При публикации нового периода удаляются сообщения всех других периодов.
    """
    # Открываем соединение с базой
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()

        # Берём период
        cur.execute(
            """
            SELECT id, title, created_at, year
            FROM periods
            WHERE id = ? AND chat_id = ?
            """,
            (period_id, chat_id),
        )
        row = cur.fetchone()
        if not row:
            return

        period = {
            "id": row[0],
            "title": row[1],
            "created_at": row[2],
            "year": row[3],
        }

        # Выясняем, есть ли настроенная тема для рейтингов в этом чате
        cur.execute(
            """
            SELECT topic_id FROM rating_topics
            WHERE chat_id = ?
            """,
            (chat_id,),
        )
        topic_row = cur.fetchone()
        if not topic_row:
            # Тема не настроена — просто выходим, ничего не публикуем
            return
        topic_id = int(topic_row[0])

        # Получаем (отсортированный) рейтинг за период
        ratings = get_ratings_for_period(period_id)
        if not ratings:
            # Нет строк рейтинга — нет смысла публиковать
            return

        # Собираем текстовое сообщение в табличном виде
        text = format_ratings_table(str(period["title"]), ratings)

        # Проверяем, есть ли уже сообщение для этого периода
        cur.execute(
            """
            SELECT message_id, topic_id FROM period_messages
            WHERE period_id = ? AND chat_id = ?
            """,
            (period_id, chat_id),
        )
        msg_row = cur.fetchone()

        if msg_row:
            message_id = int(msg_row[0])
            stored_topic_id = int(msg_row[1]) if msg_row[1] else topic_id
            # Пытаемся отредактировать существующее сообщение
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_thread_id=stored_topic_id,
                    message_id=message_id,
                    text=text,
                    parse_mode=ParseMode.MARKDOWN,
                )
                return
            except Exception:
                # Если не получилось (сообщение удалено и т.п.) — пытаемся удалить старое сообщение
                # перед созданием нового, чтобы избежать дубликатов
                try:
                    await context.bot.delete_message(
                        chat_id=chat_id,
                        message_id=message_id,
                    )
                except Exception:
                    # Если удаление не удалось (сообщение уже удалено и т.п.) — просто продолжаем
                    pass

        # Создаём новое сообщение в нужной теме
        sent = await context.bot.send_message(
            chat_id=chat_id,
            message_thread_id=topic_id,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
        )

        # Сохраняем/обновляем связку период -> сообщение
        cur.execute(
            """
            INSERT INTO period_messages (period_id, chat_id, topic_id, message_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(period_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                topic_id = excluded.topic_id,
                message_id = excluded.message_id
            """,
            (period_id, chat_id, topic_id, sent.message_id),
        )
        conn.commit()
    finally:
        conn.close()


def is_user_admin(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Проверить, является ли пользователь админом в чате."""
    # context.bot.get_chat_member — асинхронная, но мы будем вызывать её в хэндлере
    raise RuntimeError("Эта функция должна вызываться только из асинхронного контекста.")


async def check_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Асинхронная проверка, что пользователь — админ чата."""
    if update.effective_chat is None or update.effective_user is None:
        return False

    chat = update.effective_chat
    user = update.effective_user

    member = await context.bot.get_chat_member(chat.id, user.id)
    return member.status in ("administrator", "creator")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /start — краткая помощь."""
    await update.message.reply_text(
        "Привет! Я бот рейтинга.\n\n"
        "⚙️ Основные команды:\n"
        "• /menu — открыть меню с кнопками.\n\n"
        "После первичной настройки рекомендуется использовать команды только через /menu "
        "в одной рабочей теме чата.",
        parse_mode=ParseMode.MARKDOWN,
    )


def build_main_menu_keyboard() -> InlineKeyboardMarkup:
    """Собрать inline-меню бота с основными действиями."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📊 Рейтинг и итоги месяца",
                    callback_data="menu_rating_full",
                ),
            ],
            [
                InlineKeyboardButton(
                    "➕ Добавить день",
                    callback_data="menu_add_day",
                ),
            ],
            [
                InlineKeyboardButton(
                    "✏️ Правка игрока",
                    callback_data="menu_set_score_help",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🕒 История дней",
                    callback_data="menu_days_history_help",
                ),
            ],
            [
                InlineKeyboardButton(
                    "✨ Стикер месяца",
                    callback_data="menu_set_month_sticker_help",
                ),
            ],
            [
                InlineKeyboardButton(
                    "📅 Создать прошедший период",
                    callback_data="menu_create_past_period",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🗑 Сбросить все данные",
                    callback_data="menu_reset_all",
                ),
            ],
            [
                InlineKeyboardButton(
                    "🚪 Выйти из меню",
                    callback_data="menu_close",
                ),
            ],
        ]
    )


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать удобное меню с основными действиями."""
    if update.message is None:
        return

    if update.effective_chat is not None:
        chat_id = update.effective_chat.id
        thread_id = update.message.message_thread_id
        control_topic_id = get_control_topic_id(chat_id)
        if control_topic_id is not None and thread_id != control_topic_id:
            await update.message.reply_text(
                "Меню бота доступно только в настроенной рабочей теме чата."
            )
            return

    await update.message.reply_text(
        "Ваше меню кнопок:",
        reply_markup=build_main_menu_keyboard(),
    )


async def set_ratings_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Привязать текущую тему (topic) в группе как тему для итоговых сообщений по месяцам.

    Команду должен вызывать админ внутри нужной темы.
    """
    if update.message is None or update.effective_chat is None:
        return

    chat = update.effective_chat
    user = update.effective_user
    if user is None:
        return

    # Разрешаем только администраторам
    if not await check_admin(update, context):
        await update.message.reply_text("Эту команду могут использовать только администраторы чата.")
        return

    thread_id = update.message.message_thread_id
    if thread_id is None:
        await update.message.reply_text(
            "Похоже, в этом чате не включены темы, или команда вызвана не внутри темы.\n"
            "Откройте нужную тему и выполните /set_ratings_topic ещё раз."
        )
        return

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO rating_topics (chat_id, topic_id)
            VALUES (?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET topic_id = excluded.topic_id
            """,
            (chat.id, thread_id),
        )
        conn.commit()
    finally:
        conn.close()

    await update.message.reply_text(
        "Эта тема теперь привязана как место для итоговых сообщений по месяцам.\n"
        "После /add_day и /set_score сообщение с рейтингом за месяц "
        "будет обновляться здесь (по одному сообщению на месяц)."
    )


async def set_control_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Привязать текущую тему (topic) в группе как рабочую тему для команд бота.

    После настройки команды (/menu, /add_day, /set_score, /days_history, /set_month_sticker)
    будут обрабатываться только в этой теме. Итоговый рейтинг по-прежнему публикуется
    в теме, настроенной через /set_ratings_topic.
    """
    if update.message is None or update.effective_chat is None:
        return

    chat = update.effective_chat
    user = update.effective_user
    if user is None:
        return

    # Разрешаем только администраторам
    if not await check_admin(update, context):
        await update.message.reply_text("Эту команду могут использовать только администраторы чата.")
        return

    thread_id = update.message.message_thread_id
    if thread_id is None:
        await update.message.reply_text(
            "Похоже, в этом чате не включены темы, или команда вызвана не внутри темы.\n"
            "Откройте нужную тему и выполните /set_control_topic ещё раз."
        )
        return

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO control_topics (chat_id, topic_id)
            VALUES (?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET topic_id = excluded.topic_id
            """,
            (chat.id, thread_id),
        )
        conn.commit()
    finally:
        conn.close()

    await update.message.reply_text(
        "Эта тема теперь привязана как рабочая для команд бота.\n"
        "Используйте /menu, /add_day, /set_score и другие команды только здесь.\n"
        "Итоговый рейтинг по-прежнему будет публиковаться в теме, настроенной через /set_ratings_topic."
    )


async def menu_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик нажатий на inline-кнопки меню."""
    query = update.callback_query
    if query is None or query.message is None:
        return

    await query.answer()

    data = query.data or ""
    chat = query.message.chat
    chat_id = chat.id

    if data == "menu_rating_full":
        period = get_or_create_current_period(chat_id)
        if period is None:
            await query.message.reply_text(
                "Пока нет сохранённых рейтингов. "
                "Сначала добавьте хотя бы один игровой день через /add_day."
            )
            return

        ratings = get_ratings_for_period(int(period["id"]))
        if not ratings:
            await query.message.reply_text(
                "Для последнего периода нет сохранённых строк рейтинга."
            )
            return

        text = format_ratings_table(str(period["title"]), ratings)

        await query.message.reply_text(
            text,
            parse_mode=ParseMode.MARKDOWN,
        )
        # После показа рейтинга ещё раз показываем меню
        await query.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    if data == "menu_add_day":
        # Запускаем сценарий добавления дня: просим ввести результаты
        user = query.from_user
        if user is None:
            return

        # Проверяем, что это админ (по статусу в чате)
        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Помечаем, что ждём от этого пользователя результаты за день для этого чата
        PENDING_ADD_DAY_INPUT[user.id] = chat_id

        await query.message.reply_text(
            "Отправьте одним сообщением результаты за текущий день в формате:\n"
            "1 Эд - 3*\n2 Влад - 1\n3 Вася - 0\n\n"
            "Число после дефиса — сколько игр выиграл игрок за день.\n"
            "Звёздочка * после числа отмечает победителя дня (может быть несколько).\n"
            "Чтобы отменить, напишите 'отмена'."
        )
        return

    if data == "menu_set_month_sticker_help":
        # Запускаем такой же сценарий, как у команды /set_month_sticker:
        # просим админа ввести новый стикер.
        user = query.from_user
        if user is None:
            return

        # Проверка, что это админ (по статусу в чате)
        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Помечаем, что ждём от этого пользователя стикер для этого чата
        PENDING_SET_MONTH_STICKER[user.id] = chat_id

        await query.message.reply_text(
            "Введите новый стикер для текущего месяца одним сообщением.\n"
            "Например: ❄️ или 🏆.\n"
            "Чтобы отменить, напишите слово 'отмена'."
        )
        return

    if data == "menu_set_score_help":
        # Запускаем интерактивный режим для правки игрока
        user = query.from_user
        if user is None:
            return

        # Проверка, что это админ (по статусу в чате)
        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Помечаем, что ждём от этого пользователя данные для правки игрока для этого чата
        PENDING_SET_SCORE_INPUT[user.id] = chat_id

        await query.message.reply_text(
            "Введите данные для правки игрока в формате:\n"
            "Имя 3 10\n\n"
            "где:\n"
            "- Имя — имя игрока (может состоять из нескольких слов)\n"
            "- 3 — количество выигранных дней за месяц\n"
            "- 10 — суммарное количество выигранных игр за месяц\n\n"
            "Пример: Эд 3 10\n"
            "Чтобы отменить, напишите слово 'отмена'."
        )
        return

    if data == "menu_reset_all":
        # Первый шаг подтверждения сброса всех данных
        user = query.from_user
        if user is None:
            return

        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Проверяем, есть ли данные для сброса
        conn = sqlite3.connect(DB_PATH)
        periods_count = 0
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM periods WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            periods_count = row[0] if row else 0
        finally:
            conn.close()

        if periods_count == 0:
            await query.message.reply_text(
                "Нет сохранённых данных для этого чата — нечего сбрасывать."
            )
            return

        confirm_keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Да, сбросить все данные",
                        callback_data="menu_reset_all_confirm",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "❌ Отмена",
                        callback_data="menu_reset_all_cancel",
                    ),
                ],
            ]
        )

        await query.message.reply_text(
            "ВНИМАНИЕ: будут удалены ВСЕ периоды и все связанные данные\n"
            f"для этого чата (всего периодов: {periods_count}).\n\n"
            "Это действие нельзя отменить.\n\n"
            "Если вы уверены, нажмите «✅ Да, сбросить все данные».",
            reply_markup=confirm_keyboard,
        )
        return

    if data == "menu_reset_all_confirm":
        user = query.from_user
        if user is None:
            return

        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Подсчитываем количество периодов перед удалением
        conn = sqlite3.connect(DB_PATH)
        periods_count = 0
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM periods WHERE chat_id = ?",
                (chat_id,),
            )
            row = cur.fetchone()
            periods_count = row[0] if row else 0
            
            if periods_count == 0:
                await query.message.reply_text(
                    "Нет сохранённых данных для этого чата — нечего сбрасывать."
                )
                await query.message.reply_text(
                    "Ваше меню кнопок:",
                    reply_markup=build_main_menu_keyboard(),
                )
                return
            
            # Удаляем все периоды для этого чата; благодаря ON DELETE CASCADE в БД
            # будут удалены и связанные ratings/add_day_events/period_messages.
            cur.execute("DELETE FROM periods WHERE chat_id = ?", (chat_id,))
            
            # Также удаляем настройки тем для этого чата
            cur.execute("DELETE FROM rating_topics WHERE chat_id = ?", (chat_id,))
            cur.execute("DELETE FROM control_topics WHERE chat_id = ?", (chat_id,))
            
            conn.commit()
        finally:
            conn.close()

        await query.message.reply_text(
            f"Все данные для этого чата были полностью сброшены.\n"
            f"Удалено периодов: {periods_count}",
        )
        await query.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    if data == "menu_reset_all_cancel":
        await query.message.reply_text("Сброс всех данных отменён.")
        await query.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    if data == "menu_create_past_period":
        # Запускаем интерактивный режим для создания прошедшего периода
        user = query.from_user
        if user is None:
            return

        # Проверка, что это админ (по статусу в чате)
        member = await context.bot.get_chat_member(chat_id, user.id)
        if member.status not in ("administrator", "creator"):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        # Помечаем, что ждём от этого пользователя данные для создания периода для этого чата
        PENDING_CREATE_PAST_PERIOD[user.id] = chat_id

        await query.message.reply_text(
            "Введите месяц и год для создания прошедшего периода в формате:\n"
            "MM.YYYY\n\n"
            "где:\n"
            "- MM — номер месяца (01-12)\n"
            "- YYYY — год (например, 2025)\n\n"
            "Пример: 01.2025 (для января 2025 года)\n"
            "Чтобы отменить, напишите слово 'отмена'."
        )
        return

    if data == "menu_days_history_help":
        # Показать историю дней за текущий месяц в виде таблицы
        if not await check_admin(update, context):
            await query.message.reply_text(
                "Эту кнопку могут использовать только администраторы чата."
            )
            return

        period = get_or_create_current_period(chat_id)
        if period is None:
            await query.message.reply_text(
                "Нет сохранённого периода. "
                "Сначала добавьте хотя бы один игровой день через /add_day."
            )
            return

        history_text = _build_days_history_table(chat_id, period)
        if history_text is None:
            await query.message.reply_text(
                "Для текущего периода ещё не было применений /add_day."
            )
            return

        await query.message.reply_text(history_text)
        return

    if data == "menu_close":
        # Убираем клавиатуру меню
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    help_texts = {
        "menu_set_month_sticker_help": (
            "✨ Стикер месяца (/set_month_sticker)\n\n"
            "Команда вида:\n"
            "/set_month_sticker ❄️\n\n"
            "Ставит указанный эмодзи-стикер в заголовок текущего месяца, например:\n"
            "❄️ Февраль 2026 ❄️."
        ),
    }

    if data in help_texts:
        await query.message.reply_text(
            help_texts[data],
        )
        # После подсказки снова показываем меню
        await query.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )


async def set_month_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Админская команда для смены "стикера" (эмодзи) в заголовке текущего месяца.

    Пример:
      /set_month_sticker ❄️
    или
      /set_month_sticker 🏆
    """
    if update.message is None or update.effective_chat is None:
        return

    chat_id = update.effective_chat.id

    if not await check_admin(update, context):
        await update.message.reply_text(
            "Эту команду могут использовать только администраторы чата."
        )
        return

    thread_id = update.message.message_thread_id
    control_topic_id = get_control_topic_id(chat_id)
    if control_topic_id is not None and thread_id != control_topic_id:
        await update.message.reply_text(
            "Команда /set_month_sticker доступна только в настроенной рабочей теме чата."
        )
        return

    user = update.effective_user
    if user is None:
        return

    # Если стикер передан аргументом — сразу применяем его (быстрый режим)
    if context.args:
        sticker = " ".join(context.args).strip()
        await _apply_month_sticker_for_chat(chat_id, sticker, context)
        await update.message.reply_text(
            f"Заголовок текущего месяца обновлён:\n"
            f"{sticker} ... (см. тему с итоговым сообщением)"
        )
        await update.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    # Иначе запускаем пошаговый диалог:
    # помечаем, что от этого пользователя в этом чате ждём эмодзи
    PENDING_SET_MONTH_STICKER[user.id] = chat_id

    await update.message.reply_text(
        "Отправьте эмодзи-стикер одним сообщением в этот чат.\n"
        "Например: ❄️ или 🏆.\n"
        "Чтобы отменить, напишите слово 'отмена'."
    )


async def _apply_month_sticker_for_chat(
    chat_id: int, sticker: str, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Вспомогательная функция: обновить заголовок текущего месяца
    для заданного чата и перепубликовать итоговое сообщение.
    """
    # Берём (или создаём) текущий период
    period = get_or_create_current_period(chat_id)

    # Определяем месяц/год по дате периода
    try:
        created = datetime.fromisoformat(str(period["created_at"]))
        month = created.month
        year = created.year
    except Exception:
        now = datetime.utcnow()
        month = now.month
        year = now.year

    month_name = MONTH_NAMES_RU[month - 1]
    new_title = f"{sticker} {month_name} {year} {sticker}"

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE periods SET title = ? WHERE id = ?",
            (new_title, int(period["id"])),
        )
        conn.commit()
    finally:
        conn.close()

    # Обновляем итоговое сообщение, если оно используется
    await publish_period_summary(context, chat_id, int(period["id"]))  # type: ignore[arg-type]


async def handle_group_text_flows(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Обработка группового текста для пошаговых сценариев:
    - выбор стикера месяца после /set_month_sticker
    - ввод результатов дня после кнопки "Добавить день" в меню
    - ввод данных для правки игрока после кнопки "Правка игрока" в меню
    - создание прошедшего периода после кнопки "Создать прошедший период"
    - ввод результатов прошедшего периода после его создания.
    """
    if update.message is None or update.effective_chat is None:
        return

    chat_id = update.effective_chat.id
    user = update.effective_user
    if user is None:
        return

    text = (update.message.text or "").strip()
    if not text:
        return

    # Проверяем, находится ли пользователь в состоянии ожидания ввода
    # Если да, то разрешаем обработку независимо от темы (для удобства)
    is_pending_set_score = (
        PENDING_SET_SCORE_INPUT.get(user.id) is not None
        and PENDING_SET_SCORE_INPUT.get(user.id) == chat_id
    )
    is_pending_add_day = (
        PENDING_ADD_DAY_INPUT.get(user.id) is not None
        and PENDING_ADD_DAY_INPUT.get(user.id) == chat_id
    )
    is_pending_sticker = (
        PENDING_SET_MONTH_STICKER.get(user.id) is not None
        and PENDING_SET_MONTH_STICKER.get(user.id) == chat_id
    )
    is_pending_create_period = (
        PENDING_CREATE_PAST_PERIOD.get(user.id) is not None
        and PENDING_CREATE_PAST_PERIOD.get(user.id) == chat_id
    )
    is_pending_past_period_results = (
        PENDING_PAST_PERIOD_RESULTS.get(user.id) is not None
        and PENDING_PAST_PERIOD_RESULTS.get(user.id)[0] == chat_id
    )
    is_pending_any = is_pending_set_score or is_pending_add_day or is_pending_sticker or is_pending_create_period or is_pending_past_period_results

    # Если настроена рабочая тема, игнорируем ввод в других темах
    # Но разрешаем, если пользователь находится в состоянии ожидания ввода
    control_topic_id = get_control_topic_id(chat_id)
    thread_id = update.message.message_thread_id
    if control_topic_id is not None and thread_id != control_topic_id and not is_pending_any:
        return

    # 1) Обработка выбора стикера месяца
    pending_chat_id = PENDING_SET_MONTH_STICKER.get(user.id)
    if pending_chat_id is not None and pending_chat_id == chat_id:
        if text.lower() == "отмена":
            PENDING_SET_MONTH_STICKER.pop(user.id, None)
            await update.message.reply_text("Выбор стикера отменён.")
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        sticker = text

        # Применяем стикер
        await _apply_month_sticker_for_chat(chat_id, sticker, context)

        # Сбрасываем состояние
        PENDING_SET_MONTH_STICKER.pop(user.id, None)

        await update.message.reply_text(
            f"Заголовок текущего месяца обновлён на:\n{sticker} ... (см. тему с итоговым сообщением)"
        )
        await update.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    # 2) Обработка ввода результатов дня из меню
    pending_chat_id = PENDING_ADD_DAY_INPUT.get(user.id)
    if pending_chat_id is not None and pending_chat_id == chat_id:
        if text.lower() == "отмена":
            PENDING_ADD_DAY_INPUT.pop(user.id, None)
            await update.message.reply_text("Добавление дня отменено.")
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        # Пробуем распарсить результаты
        try:
            day_results = parse_day_results_message(text)
        except ValueError as e:
            await update.message.reply_text(
                f"Не удалось распознать результаты: {e}\n"
                "Убедитесь, что формат такой:\n"
                "1 Эд - 3*\n2 Влад - 1\n3 Вася - 0\n\n"
                "и попробуйте ещё раз или напишите 'отмена'."
            )
            return

        # Получаем или создаём период текущего месяца
        period = get_or_create_current_period(chat_id)
        winner_names, lines = _compute_day_winners_and_summary(period["title"], day_results)

        # Сразу применяем изменения и публикуем итог в рабочую тему
        await _apply_add_day_changes(
            group_chat_id=chat_id,
            period_id=int(period["id"]),
            day_results=day_results,
            winner_names=winner_names,
            lines=lines,
            raw_text=text,
            user=user,
            context=context,
            control_topic_id=control_topic_id,
        )

        # Сбрасываем флаг ожидания ввода в чате
        PENDING_ADD_DAY_INPUT.pop(user.id, None)

        await update.message.reply_text(
            "Изменения за день применены. Итог по игрокам отправлен в рабочую тему."
        )
        await update.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    # 3) Обработка ввода данных для правки игрока из меню
    pending_chat_id_set_score = PENDING_SET_SCORE_INPUT.get(user.id)
    if pending_chat_id_set_score is not None and pending_chat_id_set_score == chat_id:
        if text.lower() == "отмена":
            PENDING_SET_SCORE_INPUT.pop(user.id, None)
            await update.message.reply_text("Правка игрока отменена.")
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        # Парсим ввод: "Имя 3 10" или "Имя Игрока 3 10"
        parts = text.strip().split()
        if len(parts) < 3:
            await update.message.reply_text(
                "Неверный формат.\n"
                "Введите данные в формате: Имя 3 10\n"
                "где 3 — выигранных дней, 10 — выигранных игр.\n"
                "Пример: Эд 3 10\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
            return

        try:
            days_won = int(parts[-2])
            games_won = int(parts[-1])
        except ValueError:
            await update.message.reply_text(
                "Количество выигранных дней и игр должны быть числами.\n"
                "Пример: Эд 3 10\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
            return

        name = " ".join(parts[:-2]).strip()
        if not name:
            await update.message.reply_text(
                "Не указано имя игрока.\n"
                "Введите данные в формате: Имя 3 10\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
            return

        # Получаем текущий период
        period = get_or_create_current_period(chat_id)
        if period is None:
            PENDING_SET_SCORE_INPUT.pop(user.id, None)
            await update.message.reply_text(
                "Нет текущего периода. "
                "Сначала добавьте хотя бы один игровой день через /add_day."
            )
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        period_id = int(period["id"])

        # Применяем изменения
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE ratings
                SET score = ?, games = ?
                WHERE period_id = ? AND player_name = ?
                """,
                (days_won, games_won, period_id, name),
            )
            if cur.rowcount == 0:
                # Если такой строки нет — создаём новую внизу списка
                cur.execute(
                    """
                    SELECT COALESCE(MAX(place), 0) + 1 FROM ratings WHERE period_id = ?
                    """,
                    (period_id,),
                )
                row = cur.fetchone()
                next_place = row[0] if row and row[0] else 1

                cur.execute(
                    """
                    INSERT INTO ratings (period_id, place, player_name, score, games)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (period_id, next_place, name, days_won, games_won),
                )

            conn.commit()
        finally:
            conn.close()

        # Обновляем итоговое сообщение за месяц (если тема настроена)
        await publish_period_summary(context, chat_id, period_id)

        # Сбрасываем флаг ожидания ввода
        PENDING_SET_SCORE_INPUT.pop(user.id, None)

        await update.message.reply_text(
            f"Обновлён игрок *{name}* — {days_won} выигранных дней, "
            f"{games_won} выигранных игр за месяц в периоде "
            f"*{period['title']} {period.get('year') or ''}*.",
            parse_mode=ParseMode.MARKDOWN,
        )
        await update.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    # 4) Обработка создания прошедшего периода из меню
    pending_chat_id_create_period = PENDING_CREATE_PAST_PERIOD.get(user.id)
    if pending_chat_id_create_period is not None and pending_chat_id_create_period == chat_id:
        if text.lower() == "отмена":
            PENDING_CREATE_PAST_PERIOD.pop(user.id, None)
            await update.message.reply_text("Создание прошедшего периода отменено.")
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        # Парсим ввод: "MM.YYYY" (например, "01.2025")
        try:
            parts = text.strip().split(".")
            if len(parts) != 2:
                raise ValueError("Неверный формат")
            
            month = int(parts[0])
            year = int(parts[1])
            
            if month < 1 or month > 12:
                raise ValueError("Месяц должен быть от 1 до 12")
            
            if year < 2000 or year > 2100:
                raise ValueError("Год должен быть от 2000 до 2100")
            
        except ValueError as e:
            await update.message.reply_text(
                f"Неверный формат: {e}\n"
                "Введите дату в формате: MM.YYYY\n"
                "где MM — номер месяца (01-12), YYYY — год.\n"
                "Пример: 01.2025 (для января 2025 года)\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
            return

        # Создаём период
        try:
            # Проверяем, существует ли уже период
            conn = sqlite3.connect(DB_PATH)
            period_exists = False
            existing_period = None
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    SELECT id, title, created_at, year
                    FROM periods
                    WHERE chat_id = ? AND year = ?
                    ORDER BY datetime(created_at) DESC
                    """,
                    (chat_id, year),
                )
                periods = cur.fetchall()
                
                for period_row in periods:
                    try:
                        created = datetime.fromisoformat(str(period_row[2]))
                        if created.year == year and created.month == month:
                            period_exists = True
                            existing_period = {
                                "id": period_row[0],
                                "title": period_row[1],
                                "created_at": period_row[2],
                                "year": period_row[3],
                            }
                            break
                    except Exception:
                        continue
            finally:
                conn.close()
            
            # Сбрасываем флаг ожидания ввода даты
            PENDING_CREATE_PAST_PERIOD.pop(user.id, None)
            
            if period_exists and existing_period:
                # Период уже существует - предлагаем перезаписать данные
                period = existing_period
                await update.message.reply_text(
                    f"Период *{period['title']}* уже существует.\n"
                    f"Вы можете перезаписать данные этого периода.",
                    parse_mode=ParseMode.MARKDOWN,
                )
            else:
                # Создаём новый период
                period = create_period_for_date(chat_id, month, year)
                await update.message.reply_text(
                    f"Создан период: *{period['title']}*",
                    parse_mode=ParseMode.MARKDOWN,
                )
            
            # Сохраняем период для ввода результатов (как для нового, так и для существующего)
            PENDING_PAST_PERIOD_RESULTS[user.id] = (chat_id, int(period["id"]))
            
            await update.message.reply_text(
                f"Введите результаты за период *{period['title']}* в формате:\n"
                f"Влад 3 10\n"
                f"Эд 2 5\n"
                f"Вася 3 8\n\n"
                f"где первая цифра — количество выигранных дней,\n"
                f"вторая цифра — количество выигранных игр за месяц.\n"
                f"Каждый игрок на отдельной строке.\n\n"
                f"Существующие данные будут перезаписаны.\n"
                f"Чтобы отменить, напишите 'отмена'.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception as e:
            await update.message.reply_text(
                f"Ошибка при создании периода: {e}\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
        return

    # 5) Обработка ввода результатов прошедшего периода
    pending_past_period_data = PENDING_PAST_PERIOD_RESULTS.get(user.id)
    if pending_past_period_data is not None and pending_past_period_data[0] == chat_id:
        if text.lower() == "отмена":
            PENDING_PAST_PERIOD_RESULTS.pop(user.id, None)
            await update.message.reply_text("Ввод результатов прошедшего периода отменён.")
            await update.message.reply_text(
                "Ваше меню кнопок:",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        period_id = pending_past_period_data[1]
        
        # Парсим многострочный ввод результатов
        lines = text.strip().split("\n")
        players_data = []
        
        for line in lines:
            line = line.strip()
            if not line:
                continue
            
            parts = line.split()
            if len(parts) < 3:
                await update.message.reply_text(
                    f"Неверный формат строки: {line}\n"
                    "Каждая строка должна быть в формате: Имя дни игры\n"
                    "Пример: Влад 3 10\n"
                    "Попробуйте ещё раз или напишите 'отмена'."
                )
                return
            
            try:
                days_won = int(parts[-2])
                games_won = int(parts[-1])
                name = " ".join(parts[:-2]).strip()
                
                if not name:
                    await update.message.reply_text(
                        f"Не указано имя игрока в строке: {line}\n"
                        "Попробуйте ещё раз или напишите 'отмена'."
                    )
                    return
                
                players_data.append({
                    "name": name,
                    "days": days_won,
                    "games": games_won,
                })
            except ValueError:
                await update.message.reply_text(
                    f"Неверный формат чисел в строке: {line}\n"
                    "Количество дней и игр должны быть числами.\n"
                    "Попробуйте ещё раз или напишите 'отмена'."
                )
                return
        
        if not players_data:
            await update.message.reply_text(
                "Не найдено данных об игроках.\n"
                "Введите результаты в формате:\n"
                "Влад 3 10\n"
                "Эд 2 5\n"
                "Попробуйте ещё раз или напишите 'отмена'."
            )
            return
        
        # Применяем данные к периоду
        conn = sqlite3.connect(DB_PATH)
        try:
            cur = conn.cursor()
            
            # Получаем информацию о периоде
            cur.execute(
                """
                SELECT id, title FROM periods
                WHERE id = ? AND chat_id = ?
                """,
                (period_id, chat_id),
            )
            period_row = cur.fetchone()
            if not period_row:
                PENDING_PAST_PERIOD_RESULTS.pop(user.id, None)
                await update.message.reply_text(
                    "Ошибка: период не найден."
                )
                await update.message.reply_text(
                    "Ваше меню кнопок:",
                    reply_markup=build_main_menu_keyboard(),
                )
                return
            
            period_title = period_row[1]
            
            # Удаляем все старые данные периода перед добавлением новых (полная перезапись)
            cur.execute(
                "DELETE FROM ratings WHERE period_id = ?",
                (period_id,),
            )
            
            # Добавляем новые данные игроков
            place = 1
            for player in players_data:
                cur.execute(
                    """
                    INSERT INTO ratings (period_id, place, player_name, score, games)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (period_id, place, player["name"], player["days"], player["games"]),
                )
                place += 1
            
            conn.commit()
        finally:
            conn.close()
        
        # Обновляем итоговое сообщение за месяц (если тема настроена)
        await publish_period_summary(context, chat_id, period_id)
        
        # Сбрасываем флаг ожидания ввода
        PENDING_PAST_PERIOD_RESULTS.pop(user.id, None)
        
        await update.message.reply_text(
            f"Результаты за период *{period_title}* успешно добавлены.\n"
            f"Добавлено игроков: {len(players_data)}",
            parse_mode=ParseMode.MARKDOWN,
        )
        await update.message.reply_text(
            "Ваше меню кнопок:",
            reply_markup=build_main_menu_keyboard(),
        )
        return


async def _apply_add_day_changes(
    group_chat_id: int,
    period_id: int,
    day_results: List[Dict[str, int | str]],
    winner_names: set[str],
    lines: List[str],
    raw_text: str,
    user,
    context: ContextTypes.DEFAULT_TYPE,
    control_topic_id: Optional[int] = None,
) -> None:
    """
    Применить результаты за один день к рейтингу:
    - обновить таблицу ratings,
    - записать событие в add_day_events,
    - отправить итог по игрокам в рабочую тему (если настроена),
    - обновить итоговое сообщение за месяц в настроенной теме результатов.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()

        # Определяем локальную дату (день) для текущего события.
        # Используем локальное время сервера; при необходимости часовой пояс
        # можно настроить на уровне ОС/окружения.
        now = datetime.now()
        event_date = now.date().isoformat()

        # 1. Ищем, не было ли уже добавления дня для этого чата/периода в эту дату.
        cur.execute(
            """
            SELECT id, raw_text
            FROM add_day_events
            WHERE chat_id = ? AND period_id = ? AND event_date = ?
            ORDER BY datetime(created_at) DESC
            LIMIT 1
            """,
            (group_chat_id, period_id, event_date),
        )
        existing_event = cur.fetchone()

        if existing_event:
            # Если событие за этот день уже было, откатываем его вклад в рейтинг.
            existing_id, prev_raw_text = existing_event
            try:
                prev_day_results = parse_day_results_message(str(prev_raw_text))
                # Нам нужны только имена победителей; заголовок периода здесь не важен
                prev_winner_names, _ = _compute_day_winners_and_summary(
                    "", prev_day_results
                )
            except Exception:
                prev_day_results = []
                prev_winner_names = set()

            for r in prev_day_results:
                name = str(r["name"])
                games_prev = int(r["games_today"])
                is_prev_winner = name in prev_winner_names

                # Текущие значения игрока
                cur.execute(
                    """
                    SELECT score, games FROM ratings
                    WHERE period_id = ? AND player_name = ?
                    """,
                    (period_id, name),
                )
                row = cur.fetchone()
                if not row:
                    continue

                score, games = int(row[0] or 0), int(row[1] or 0)
                score -= 1 if is_prev_winner else 0
                games -= games_prev
                if score < 0:
                    score = 0
                if games < 0:
                    games = 0

                cur.execute(
                    """
                    UPDATE ratings
                    SET score = ?, games = ?
                    WHERE period_id = ? AND player_name = ?
                    """,
                    (score, games, period_id, name),
                )

            # Удаляем старое событие за этот день
            cur.execute(
                "DELETE FROM add_day_events WHERE id = ?",
                (existing_id,),
            )

        # 2. Применяем новые результаты дня.

        # Вычисляем следующий свободный place для возможных новых игроков
        cur.execute(
            """
            SELECT COALESCE(MAX(place), 0) FROM ratings WHERE period_id = ?
            """,
            (period_id,),
        )
        row = cur.fetchone()
        next_place = (row[0] or 0) + 1

        for r in day_results:
            name = str(r["name"])
            games_today = int(r["games_today"])
            is_day_winner = name in winner_names

            # Проверяем, есть ли уже такой игрок
            cur.execute(
                """
                SELECT id FROM ratings
                WHERE period_id = ? AND player_name = ?
                """,
                (period_id, name),
            )
            exists = cur.fetchone()

            if exists:
                # Обновляем: +1 день, +игры за день
                if is_day_winner:
                    cur.execute(
                        """
                        UPDATE ratings
                        SET score = score + 1,
                            games = games + ?
                        WHERE period_id = ? AND player_name = ?
                        """,
                        (games_today, period_id, name),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE ratings
                        SET games = games + ?
                        WHERE period_id = ? AND player_name = ?
                        """,
                        (games_today, period_id, name),
                    )
            else:
                # Создаём новую запись внизу списка
                cur.execute(
                    """
                    INSERT INTO ratings (period_id, place, player_name, score, games)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        period_id,
                        next_place,
                        name,
                        1 if is_day_winner else 0,
                        games_today,
                    ),
                )
                next_place += 1

        # Сохраняем запись об этом добавлении дня в историю
        created_at = now.isoformat()
        cur.execute(
            """
            INSERT INTO add_day_events (
                chat_id, period_id, created_at, event_date, raw_text,
                applied_by_user_id, applied_by_username
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                group_chat_id,
                period_id,
                created_at,
                event_date,
                str(raw_text),
                user.id,
                user.username or "",
            ),
        )

        conn.commit()
    finally:
        conn.close()

    # Отправляем итоговый результат только в рабочую тему (если настроена)
    if control_topic_id is not None:
        try:
            await context.bot.send_message(
                chat_id=group_chat_id,
                message_thread_id=control_topic_id,
                text="\n".join(lines),
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            # Если по какой-то причине не удалось написать в рабочую тему, просто игнорируем
            pass

    # Обновляем/создаём итоговое сообщение за месяц в отдельной теме (если настроена)
    await publish_period_summary(context, group_chat_id, period_id)


def _build_days_history_table(
    chat_id: int, period: Dict[str, int | str]
) -> Optional[str]:
    """
    Построить текстовую таблицу истории дней для заданного периода.

    Формат:
    История дней для периода: ⭐ Февраль 2026 ⭐

       №    Влад   Эд   Вася
    02.16     1       2       3
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT event_date, created_at, raw_text
            FROM add_day_events
            WHERE chat_id = ? AND period_id = ?
            ORDER BY date(event_date) ASC, datetime(created_at) ASC
            """,
            (chat_id, int(period["id"])),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    if not rows:
        return None

    day_entries: List[Dict[str, object]] = []
    all_players: List[str] = []

    for event_date, created_at, raw_text in rows:
        # Определяем человекочитаемую дату в формате mm.dd
        date_str: str
        source_date: Optional[str] = None
        if event_date:
            source_date = str(event_date)
        else:
            try:
                dt = datetime.fromisoformat(str(created_at))
                source_date = dt.date().isoformat()
            except Exception:
                source_date = None

        if source_date:
            try:
                dt = datetime.fromisoformat(source_date)
                date_str = dt.strftime("%m.%d")
            except Exception:
                date_str = source_date
        else:
            date_str = str(created_at)

        try:
            day_results = parse_day_results_message(str(raw_text))
        except Exception:
            continue

        scores: Dict[str, int] = {}
        for r in day_results:
            name = str(r["name"])
            games_today = int(r["games_today"])
            scores[name] = games_today

            if name not in all_players:
                all_players.append(name)

        day_entries.append({"date": date_str, "scores": scores})

    if not day_entries or not all_players:
        return None

    title_text = str(period["title"])

    lines: List[str] = []
    lines.append("История дней для периода:")
    lines.append("")
    lines.append(f"{title_text}")
    lines.append("")

    # Шапка таблицы
    header = "    №    " + "   ".join(all_players)
    lines.append(header)

    # Строки по дням
    for entry in day_entries:
        scores = entry["scores"]  # type: ignore[assignment]
        row_values: List[str] = []
        for name in all_players:
            value = scores.get(name, 0)  # type: ignore[assignment]
            row_values.append(str(value))
        # В колонке № показываем сам день в формате mm.dd
        line = f"{entry['date']}      " + "        ".join(row_values)  # type: ignore[index]
        lines.append(line)

    return "\n".join(lines)


async def days_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Показать историю всех применённых /add_day для текущего (последнего) периода чата.
    Только для админов.
    """
    if update.message is None or update.effective_chat is None:
        return

    chat_id = update.effective_chat.id

    if not await check_admin(update, context):
        await update.message.reply_text("Эту команду могут использовать только администраторы чата.")
        return

    thread_id = update.message.message_thread_id
    control_topic_id = get_control_topic_id(chat_id)
    if control_topic_id is not None and thread_id != control_topic_id:
        await update.message.reply_text(
            "Команда /days_history доступна только в настроенной рабочей теме чата."
        )
        return

    period = get_or_create_current_period(chat_id)
    if period is None:
        await update.message.reply_text(
            "Нет сохранённого периода. "
            "Сначала добавьте хотя бы один игровой день через /add_day."
        )
        return

    history_text = _build_days_history_table(chat_id, period)
    if history_text is None:
        await update.message.reply_text(
            "Для текущего периода ещё не было применений /add_day."
        )
        return

    await update.message.reply_text(history_text)


async def rating(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показать последний сохранённый рейтинг для этого чата."""
    if update.effective_chat is None or update.message is None:
        return

    chat_id = update.effective_chat.id
    thread_id = update.message.message_thread_id
    control_topic_id = get_control_topic_id(chat_id)
    if control_topic_id is not None and thread_id != control_topic_id:
        await update.message.reply_text(
            "Команда /rating доступна только в настроенной рабочей теме чата."
        )
        return
    period = get_or_create_current_period(chat_id)
    if period is None:
        await update.message.reply_text(
            "Пока нет сохранённых рейтингов. "
            "Сначала добавьте хотя бы один игровой день через /add_day."
        )
        return

    ratings = get_ratings_for_period(int(period["id"]))
    if not ratings:
        await update.message.reply_text("Для последнего периода нет сохранённых строк рейтинга.")
        return

    text = format_ratings_table(str(period["title"]), ratings)

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.MARKDOWN,
    )


async def set_score(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Админская команда для ручной правки:
    - количества выигранных дней,
    - количества выигранных игр за месяц
    для игрока в последнем периоде.

    Использование:
    /set_score Имя 3 10
      где 3 — количество выигранных дней,
          10 — суммарное количество выигранных игр за месяц.
    """
    if update.message is None or update.effective_chat is None:
        return

    if not await check_admin(update, context):
        await update.message.reply_text("Эту команду могут использовать только администраторы чата.")
        return

    chat_id = update.effective_chat.id
    thread_id = update.message.message_thread_id
    control_topic_id = get_control_topic_id(chat_id)
    if control_topic_id is not None and thread_id != control_topic_id:
        await update.message.reply_text(
            "Команда /set_score доступна только в настроенной рабочей теме чата."
        )
        return

    args = context.args
    if len(args) < 3:
        await update.message.reply_text(
            "Неверный формат.\n"
            "Пример: /set_score Эд 3 10"
        )
        return

    # Имя может состоять из нескольких слов, поэтому забираем всё, кроме двух последних аргументов
    try:
        days_won = int(args[-2])
        games_won = int(args[-1])
    except ValueError:
        await update.message.reply_text(
            "Количество выигранных дней и игр должны быть числами.\nПример: /set_score Эд 3 10"
        )
        return

    name = " ".join(args[:-2]).strip()

    period = get_or_create_current_period(chat_id)
    if period is None:
        await update.message.reply_text(
            "Нет текущего периода. "
            "Сначала добавьте хотя бы один игровой день через /add_day."
        )
        return

    period_id = int(period["id"])

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE ratings
            SET score = ?, games = ?
            WHERE period_id = ? AND player_name = ?
            """,
            (days_won, games_won, period_id, name),
        )
        if cur.rowcount == 0:
            # Если такой строки нет — создаём новую внизу списка
            cur.execute(
                """
                SELECT COALESCE(MAX(place), 0) + 1 FROM ratings WHERE period_id = ?
                """,
                (period_id,),
            )
            row = cur.fetchone()
            next_place = row[0] if row and row[0] else 1

            cur.execute(
                """
                INSERT INTO ratings (period_id, place, player_name, score, games)
                VALUES (?, ?, ?, ?, ?)
                """,
                (period_id, next_place, name, days_won, games_won),
            )

        conn.commit()
    finally:
        conn.close()

    await update.message.reply_text(
        f"Обновил игрока *{name}* — {days_won} выигранных дней, "
        f"{games_won} выигранных игр за месяц в периоде "
        f"*{period['title']} {period.get('year') or ''}*.",
        parse_mode=ParseMode.MARKDOWN,
    )

    # После ручной правки тоже обновляем итоговое сообщение за месяц (если тема настроена)
    await publish_period_summary(context, chat_id, period_id)


async def add_day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Админская команда для добавления сыгранного дня.
    Бот:
    - всем игрокам прибавляет выигранные игры за день,
    - определяет победителя дня по максимальному количеству выигранных игр
      и только ему (или им, если несколько с одинаковым максимумом) добавляет
      1 выигранный день.

    Использование:
    Нужен ответ /add_day на сообщение с результатами за день, например:

      1 Эд - 3
      2 Влад - 1
      3 Вася - 0

    Для каждого игрока:
    - добавляются N выигранных игр за месяц (N — число после дефиса),
    - победителю(ям) дня по максимальному N добавляется 1 выигранный день.
    """
    if update.message is None or update.effective_chat is None:
        return

    if not await check_admin(update, context):
        await update.message.reply_text("Эту команду могут использовать только администраторы чата.")
        return

    # Проверяем, что команда вызывается в рабочей теме (если настроена)
    chat_id = update.effective_chat.id
    thread_id = update.message.message_thread_id
    control_topic_id = get_control_topic_id(chat_id)
    if control_topic_id is not None and thread_id != control_topic_id:
        await update.message.reply_text(
            "Команда /add_day доступна только в настроенной рабочей теме чата."
        )
        return

    reply = update.message.reply_to_message
    if reply is None or not reply.text:
        await update.message.reply_text(
            "Пожалуйста, ответьте командой /add_day на сообщение с результатами за день "
            "в формате:\n"
            "1 Эд - 3\n2 Влад - 1\n3 Вася - 0"
        )
        return

    # Автоматически получаем (или создаём) период для текущего месяца
    period = get_or_create_current_period(chat_id)

    # Парсим результаты и сразу применяем изменения в этом чате
    raw_text = reply.text
    day_results = parse_day_results_message(raw_text)
    winner_names, lines = _compute_day_winners_and_summary(period["title"], day_results)

    user = update.effective_user
    if user is None:
        return

    await _apply_add_day_changes(
        group_chat_id=chat_id,
        period_id=int(period["id"]),
        day_results=day_results,
        winner_names=winner_names,
        lines=lines,
        raw_text=raw_text,
        user=user,
        context=context,
        control_topic_id=control_topic_id,
    )

    await update.message.reply_text(
        "Изменения за день применены. Итог по игрокам отправлен в рабочую тему."
    )
    await update.message.reply_text(
        "Ваше меню кнопок:",
        reply_markup=build_main_menu_keyboard(),
    )


async def handle_private_add_day_response(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Обработка ответов 'да'/'нет' в личке для подтверждения /add_day.
    """
    # Логика подтверждения через личные сообщения больше не используется.
    return


def get_bot_token() -> str:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Не найден токен бота. "
            "Установите переменную окружения BOT_TOKEN."
        )
    return token


async def on_startup(app) -> None:
    logger.info("Бот запущен.")


def main() -> None:
    init_db()

    token = get_bot_token()
    application = (
        ApplicationBuilder()
        .token(token)
        .post_init(on_startup)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(
        CallbackQueryHandler(menu_button_callback, pattern="^menu_")
    )
    application.add_handler(CommandHandler("set_ratings_topic", set_ratings_topic))
    application.add_handler(CommandHandler("set_control_topic", set_control_topic))
    application.add_handler(CommandHandler("set_month_sticker", set_month_sticker))
    # Ожидание ввода в группах/темах:
    # - эмодзи после /set_month_sticker
    # - результатов дня после выбора "Добавить день" в меню
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.TEXT & (~filters.COMMAND),
            handle_group_text_flows,
        )
    )
    application.add_handler(CommandHandler("rating", rating))
    application.add_handler(CommandHandler("add_day", add_day))
    application.add_handler(CommandHandler("set_score", set_score))
    application.add_handler(CommandHandler("days_history", days_history))
    # Обработчик личных ответов 'да'/'нет' для подтверждения /add_day
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & (~filters.COMMAND),
            handle_private_add_day_response,
        )
    )

    # Запускаем бота с обработкой сигналов для корректного завершения
    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Бот остановлен пользователем.")
    except Exception as e:
        logger.error(f"Критическая ошибка: {e}", exc_info=True)
        raise

