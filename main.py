import asyncio
import json
import logging
import os
import random
import sqlite3
import threading
import time
from typing import Optional

from flask import Flask
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# =========================================================
# НАСТРОЙКИ
# =========================================================

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "miraculous_game.db")

ABILITY_COOLDOWN_SECONDS = 12 * 60 * 60
TALISMAN_CHANGE_COOLDOWN_SECONDS = 24 * 60 * 60
FREEZE_DURATION_SECONDS = 12 * 60 * 60
PEACOCK_CHAIN_SECONDS = 12 * 60 * 60
FOX_SWAP_SECONDS = 12 * 60 * 60
MIRACLE_STONE_RESET_COST = 25
MIRACLE_STONE_RESET_COOLDOWN_SECONDS = 24 * 60 * 60


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger(__name__)


# =========================================================
# ТАЛИСМАНЫ
# =========================================================

TALISMANS = {
    "ladybug": {
        "name": "Божья коровка",
        "emoji": "🐞",
        "ability": "Отменяешь действие игрока",
    },
    "black_cat": {
        "name": "Чёрный кот",
        "emoji": "🐈‍⬛",
        "ability": "Заморозка игрока на 12 часов",
    },
    "butterfly": {
        "name": "Бражник",
        "emoji": "🦋",
        "ability": "Обнуляешь перезарядку силы игрока",
    },
    "peacock": {
        "name": "Павлин",
        "emoji": "🦚",
        "ability": "Создаёшь цепь с игроком на 12 часов",
    },
    "fox": {
        "name": "Лисица",
        "emoji": "🦊",
        "ability": "Меняешь талисманы двух игроков местами на 12 часов",
    },
    "bee": {
        "name": "Пчела",
        "emoji": "🐝",
        "ability": "Перехватываешь чужую силу и направляешь её на другую цель",
    },
}

FIRST_TALISMAN = "ladybug"


# =========================================================
# SQLITE
# =========================================================

def get_db():
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    return connection


def default_player(user_id: int, username: Optional[str]) -> dict:
    return {
        "user_id": user_id,
        "username": username,
        "talisman": FIRST_TALISMAN,
        "ability_used": False,
        "ability_used_at": None,
        "last_talisman_change_at": None,
        "miracle_stones": 0,
        "last_cooldown_reset_at": None,
        "frozen_until": None,
        "frozen_by": None,
        "cat_frozen_target_id": None,
        "peacock_target_id": None,
        "peacock_until": None,
        "fox_pending_first_id": None,
        "bee_pending_source_id": None,
        "bee_pending_source_talisman": None,
        "bee_pending_chat_id": None,
    }


def normalize_talisman(value) -> str:
    aliases = {
        "ladybug": "ladybug",
        "Леди Баг": "ladybug",
        "Божья коровка": "ladybug",

        "black_cat": "black_cat",
        "Чёрный кот": "black_cat",
        "Черный кот": "black_cat",
        "Супер кот": "black_cat",
        "Супер-кот": "black_cat",

        "butterfly": "butterfly",
        "Бражник": "butterfly",
        "Мотылёк": "butterfly",
        "Мотылек": "butterfly",

        "peacock": "peacock",
        "Павлин": "peacock",

        "fox": "fox",
        "Лисица": "fox",
        "Рыжая лисица": "fox",

        "bee": "bee",
        "Пчела": "bee",
        "Пчёлка": "bee",
        "Пчелка": "bee",
    }
    return aliases.get(value, FIRST_TALISMAN)


def save_player_in_db(db, player: dict) -> None:
    db.execute(
        """
        INSERT INTO players (user_id, username, data)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            data = excluded.data
        """,
        (
            player["user_id"],
            player.get("username"),
            json.dumps(player, ensure_ascii=False),
        ),
    )


def init_db() -> None:
    with get_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS players (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                data TEXT NOT NULL
            )
            """
        )

        db.execute(
            """
            CREATE TABLE IF NOT EXISTS fox_swaps (
                swap_id INTEGER PRIMARY KEY AUTOINCREMENT,
                first_user_id INTEGER NOT NULL,
                second_user_id INTEGER NOT NULL,
                first_original_talisman TEXT NOT NULL,
                second_original_talisman TEXT NOT NULL,
                expires_at REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
            """
        )

        db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_fox_swaps_first_user
            ON fox_swaps(first_user_id, active)
            """
        )

        db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_fox_swaps_second_user
            ON fox_swaps(second_user_id, active)
            """
        )

        db.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_members (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                last_seen_at REAL NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )

        db.commit()


def restore_swap_sync(swap_id: int) -> None:
    with get_db() as db:
        swap = db.execute(
            """
            SELECT *
            FROM fox_swaps
            WHERE swap_id = ? AND active = 1
            """,
            (swap_id,),
        ).fetchone()

        if swap is None:
            return

        players_to_restore = [
            (int(swap["first_user_id"]), swap["first_original_talisman"]),
            (int(swap["second_user_id"]), swap["second_original_talisman"]),
        ]

        for user_id, original_talisman in players_to_restore:
            row = db.execute(
                "SELECT data FROM players WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                continue

            try:
                player = json.loads(row["data"])
            except (TypeError, json.JSONDecodeError):
                continue

            player["talisman"] = normalize_talisman(original_talisman)
            save_player_in_db(db, player)

        db.execute(
            "UPDATE fox_swaps SET active = 0 WHERE swap_id = ?",
            (swap_id,),
        )
        db.commit()


def expire_player_swaps_sync(user_id: int) -> None:
    with get_db() as db:
        rows = db.execute(
            """
            SELECT swap_id
            FROM fox_swaps
            WHERE active = 1
              AND expires_at <= ?
              AND (first_user_id = ? OR second_user_id = ?)
            """,
            (time.time(), user_id, user_id),
        ).fetchall()

    for row in rows:
        restore_swap_sync(int(row["swap_id"]))


def find_active_swap_sync(user_id: int):
    expire_player_swaps_sync(user_id)

    with get_db() as db:
        return db.execute(
            """
            SELECT *
            FROM fox_swaps
            WHERE active = 1
              AND expires_at > ?
              AND (first_user_id = ? OR second_user_id = ?)
            LIMIT 1
            """,
            (time.time(), user_id, user_id),
        ).fetchone()


def create_fox_swap_sync(first_user_id: int, second_user_id: int) -> bool:
    if first_user_id == second_user_id:
        return False

    expire_player_swaps_sync(first_user_id)
    expire_player_swaps_sync(second_user_id)

    with get_db() as db:
        existing = db.execute(
            """
            SELECT swap_id
            FROM fox_swaps
            WHERE active = 1
              AND expires_at > ?
              AND (
                    first_user_id IN (?, ?)
                    OR second_user_id IN (?, ?)
              )
            LIMIT 1
            """,
            (
                time.time(),
                first_user_id,
                second_user_id,
                first_user_id,
                second_user_id,
            ),
        ).fetchone()

        if existing is not None:
            return False

        first_row = db.execute(
            "SELECT data FROM players WHERE user_id = ?",
            (first_user_id,),
        ).fetchone()

        second_row = db.execute(
            "SELECT data FROM players WHERE user_id = ?",
            (second_user_id,),
        ).fetchone()

        if first_row is None or second_row is None:
            return False

        try:
            first_player = json.loads(first_row["data"])
            second_player = json.loads(second_row["data"])
        except (TypeError, json.JSONDecodeError):
            return False

        first_original = normalize_talisman(first_player.get("talisman"))
        second_original = normalize_talisman(second_player.get("talisman"))

        # 🔒 Запрет обмена одинаковыми талисманами.
        if first_original == second_original:
            return False

        db.execute(
            """
            INSERT INTO fox_swaps (
                first_user_id,
                second_user_id,
                first_original_talisman,
                second_original_talisman,
                expires_at,
                active
            )
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (
                first_user_id,
                second_user_id,
                first_original,
                second_original,
                time.time() + FOX_SWAP_SECONDS,
            ),
        )

        first_player["talisman"] = second_original
        second_player["talisman"] = first_original

        save_player_in_db(db, first_player)
        save_player_in_db(db, second_player)
        db.commit()

    return True


def save_player_sync(player: dict) -> None:
    with get_db() as db:
        save_player_in_db(db, player)
        db.commit()


async def save_player(player: dict) -> None:
    save_player_sync(player)


def get_player_sync(user_id: int, username: Optional[str] = None) -> dict:
    expire_player_swaps_sync(user_id)

    with get_db() as db:
        row = db.execute(
            "SELECT data FROM players WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if row is None:
            player = default_player(user_id, username)
            player["last_talisman_change_at"] = time.time()
            save_player_in_db(db, player)
            db.commit()
            return player

        try:
            player = json.loads(row["data"])
        except (TypeError, json.JSONDecodeError):
            player = default_player(user_id, username)

        changed = False
        defaults = default_player(user_id, username)
        for key, value in defaults.items():
            if key not in player:
                player[key] = value
                changed = True

        player["user_id"] = user_id

        if username and player.get("username") != username:
            player["username"] = username
            changed = True

        normalized = normalize_talisman(player.get("talisman"))
        if player.get("talisman") != normalized:
            player["talisman"] = normalized
            changed = True

        if changed:
            save_player_in_db(db, player)
            db.commit()

        return player


async def get_player(user_id: int, username: Optional[str] = None) -> dict:
    return get_player_sync(user_id, username)


def remember_chat_member_sync(chat_id: int, user) -> None:
    if chat_id is None or user is None or getattr(user, "is_bot", True):
        return

    with get_db() as db:
        db.execute(
            """
            INSERT INTO chat_members (chat_id, user_id, username, last_seen_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                last_seen_at = excluded.last_seen_at
            """,
            (chat_id, user.id, user.username, time.time()),
        )
        db.commit()

    get_player_sync(user.id, user.username)


def random_chat_member_sync(
    chat_id: int,
    excluded_user_ids: set[int],
) -> Optional[dict]:
    with get_db() as db:
        rows = db.execute(
            "SELECT user_id FROM chat_members WHERE chat_id = ?",
            (chat_id,),
        ).fetchall()

    candidates = []
    for row in rows:
        user_id = int(row["user_id"])
        if user_id in excluded_user_ids:
            continue
        if find_active_swap_sync(user_id):
            continue
        candidates.append(user_id)

    if not candidates:
        return None

    return get_player_sync(random.choice(candidates))


async def track_chat_participants(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None or message.chat.type not in {"group", "supergroup"}:
        return

    if message.from_user is not None:
        remember_chat_member_sync(message.chat_id, message.from_user)

    replied_message = message.reply_to_message
    if replied_message and replied_message.from_user is not None:
        remember_chat_member_sync(
            message.chat_id,
            replied_message.from_user,
        )


# =========================================================
# ТАЙМЕРЫ И СОСТОЯНИЯ
# =========================================================

def now() -> float:
    return time.time()


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def format_timer(seconds_left: float) -> str:
    seconds_left = max(0, int(seconds_left))
    hours = seconds_left // 3600
    minutes = (seconds_left % 3600) // 60
    return (
        f"{hours} {_plural_ru(hours, 'час', 'часа', 'часов')} "
        f"{minutes} {_plural_ru(minutes, 'минута', 'минуты', 'минут')}"
    )


def talisman_emoji(player: dict) -> str:
    talisman = normalize_talisman(player.get("talisman"))
    return TALISMANS[talisman]["emoji"]


def ability_time_left(player: dict) -> float:
    if not player.get("ability_used"):
        return 0
    used_at = player.get("ability_used_at")
    if not used_at:
        return 0
    return max(0, ABILITY_COOLDOWN_SECONDS - (now() - float(used_at)))


def is_frozen(player: dict) -> bool:
    frozen_until = player.get("frozen_until")
    if not frozen_until:
        return False
    return now() < float(frozen_until)


def frozen_time_left(player: dict) -> float:
    frozen_until = player.get("frozen_until")
    if not frozen_until:
        return 0
    return max(0, float(frozen_until) - now())


def mark_ability_used(player: dict) -> None:
    player["ability_used"] = True
    player["ability_used_at"] = now()


def grant_miracle_stones(player: dict) -> int:
    amount = random.randint(5, 25)
    player["miracle_stones"] = int(player.get("miracle_stones", 0)) + amount
    return amount


async def get_peacock_chain_target(player: dict):
    target_id = player.get("peacock_target_id")
    chain_until = player.get("peacock_until")

    if not target_id or not chain_until:
        return None

    if now() >= float(chain_until):
        player["peacock_target_id"] = None
        player["peacock_until"] = None
        await save_player(player)
        return None

    return await get_player(int(target_id))


async def resolve_effect_target(target: dict) -> dict:
    linked_target = await get_peacock_chain_target(target)
    if linked_target is None:
        return target
    if linked_target["user_id"] == target["user_id"]:
        return target
    return linked_target


# =========================================================
# ПРОФИЛЬ
# =========================================================

def profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔄 Сменить талисман",
                    callback_data="change_talisman",
                )
            ],
            [
                InlineKeyboardButton(
                    "🛒 Перейти в магазин",
                    callback_data="shop",
                )
            ],
        ]
    )


def profile_text(player: dict) -> str:
    emoji = talisman_emoji(player)
    remaining = ability_time_left(player)
    stones = int(player.get("miracle_stones", 0))

    if remaining > 0:
        return (
            f"{emoji} Талисман: Перезаряжается\n"
            f"✨ Камни чудес: {stones}\n"
            "⏳ Следующая способность через: "
            f"{format_timer(remaining)}"
        )

    return (
        f"{emoji} Талисман: Готов к активации\n"
        f"✨ Камни чудес: {stones}\n"
        "⌛️ Способность готова к активации!"
    )


async def show_profile(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    player = await get_player(
        update.effective_user.id,
        update.effective_user.username,
    )

    text = profile_text(player)

    if update.callback_query:
        await update.callback_query.edit_message_text(
            text,
            reply_markup=profile_keyboard(),
        )
    elif update.message:
        await update.message.reply_text(
            text,
            reply_markup=profile_keyboard(),
        )


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await show_profile(update, context)


async def profile_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await show_profile(update, context)


# =========================================================
# ОТВЕТЫ ДЛЯ /POWER
# =========================================================

async def reply_already_used(
    update: Update,
    player: dict,
) -> None:
    await update.message.reply_text(
        f"{talisman_emoji(player)} Талисман уже использован!\n"
        "⏳ Подожди: "
        f"{format_timer(ability_time_left(player))}",
        reply_markup=ability_reset_keyboard(player["user_id"]),
    )


def ability_reset_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "🔄 Сбросить перезарядку",
                callback_data=f"reset_cooldown:{int(user_id)}",
            )
        ]]
    )


async def reply_not_used(
    update: Update,
    player: dict,
) -> None:
    await update.message.reply_text(
        f"{talisman_emoji(player)} Талисман не использован!\n"
        "🎲 Ответь командой в ответ на сообщение игрока"
    )


async def reply_frozen(
    update: Update,
    player: dict,
) -> None:
    await update.message.reply_text(
        "🐈‍⬛ Заморозка действует!\n"
        "⏳ Подожди: "
        f"{format_timer(frozen_time_left(player))}"
    )


# =========================================================
# СПОСОБНОСТИ ЛЕДИ БАГ
# =========================================================

async def cancel_cat_freeze(cat: dict) -> None:
    frozen_target_id = cat.get("cat_frozen_target_id")
    if not frozen_target_id:
        return

    frozen_target = await get_player(int(frozen_target_id))
    if frozen_target.get("frozen_by") == cat["user_id"]:
        frozen_target["frozen_until"] = None
        frozen_target["frozen_by"] = None
        await save_player(frozen_target)

    cat["cat_frozen_target_id"] = None
    await save_player(cat)


async def cancel_current_freeze(target: dict) -> None:
    frozen_by = target.get("frozen_by")
    if not frozen_by:
        return

    cat = await get_player(int(frozen_by))
    if cat.get("cat_frozen_target_id") == target["user_id"]:
        cat["cat_frozen_target_id"] = None
        await save_player(cat)

    target["frozen_until"] = None
    target["frozen_by"] = None
    await save_player(target)


# =========================================================
# СПОСОБНОСТЬ ЛИСИЦЫ
# =========================================================

async def use_fox_power(
    update: Update,
    player: dict,
    selected_player: dict,
    chat_id: int,
) -> None:
    fox_user_id = int(player["user_id"])
    first_id = int(selected_player["user_id"])

    if update.effective_chat.type not in {"group", "supergroup"}:
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 Лисицу можно использовать только в групповом чате"
        )
        return

    if find_active_swap_sync(first_id):
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 Этот игрок уже участвует во временном обмене"
        )
        return

    # 🔒 Проверка на одинаковые талисманы (первый выбор Лисицы).
    if normalize_talisman(player.get("talisman")) == \
       normalize_talisman(selected_player.get("talisman")):
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 У вас одинаковые талисманы — обмен бессмысленен"
        )
        return

    second_player = random_chat_member_sync(
        chat_id,
        {fox_user_id, first_id},
    )

    if second_player is None:
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 Не нашёл второго игрока для обмена. "
            "Бот выбирает среди людей, чьи сообщения видел в этом чате."
        )
        return

    # 🔒 Проверка на одинаковые талисманы (случайный второй игрок).
    if normalize_talisman(selected_player.get("talisman")) == \
       normalize_talisman(second_player.get("talisman")):
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 Подходящая пара не нашлась: "
            "у случайного второго игрока такой же талисман"
        )
        return

    success = create_fox_swap_sync(first_id, int(second_player["user_id"]))
    if not success:
        await update.message.reply_text(
            "🦊 Талисман не использован!\n"
            "🎲 Не удалось выполнить обмен. "
            "Нужны два игрока с разными талисманами, "
            "не участвующие в другом обмене"
        )
        return

    player = await get_player(fox_user_id)
    mark_ability_used(player)
    grant_miracle_stones(player)
    await save_player(player)

    await update.message.reply_text(
        "🦊 Талисман использован!\n"
        "🎲 Способность: Меняешь талисманы двух игроков "
        "местами на 12 часов"
    )


def clear_bee_pending_source(player: dict) -> None:
    player["bee_pending_source_id"] = None
    player["bee_pending_source_talisman"] = None
    player["bee_pending_chat_id"] = None


async def apply_borrowed_power(
    update: Update,
    source: dict,
    direct_target: dict,
) -> bool:
    source_talisman = normalize_talisman(source.get("talisman"))
    source_id = int(source["user_id"])
    target_id = int(direct_target["user_id"])

    if source_talisman == "bee":
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Пчела не может перехватить ход другой Пчелы"
        )
        return False

    if source_talisman == "fox":
        if find_active_swap_sync(source_id):
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Источник силы уже участвует в обмене талисманов"
            )
            return False

        if find_active_swap_sync(target_id):
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Выбранная цель уже участвует в обмене талисманов"
            )
            return False

        # 🔒 Проверка на одинаковые талисманы источника и цели.
        source_current = await get_player(source_id)
        if normalize_talisman(source_current.get("talisman")) == \
           normalize_talisman(direct_target.get("talisman")):
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 У источника и цели одинаковые талисманы — "
                "обмен бессмысленен"
            )
            return False

        if not create_fox_swap_sync(source_id, target_id):
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Не удалось поменять талисманы источника и цели"
            )
            return False

        return True

    effect_target = await resolve_effect_target(direct_target)
    effect_target_id = int(effect_target["user_id"])
    current_time = now()

    if source_talisman == "black_cat":
        if effect_target_id == source_id:
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя направить способность на её источник"
            )
            return False

        effect_target["frozen_until"] = current_time + FREEZE_DURATION_SECONDS
        effect_target["frozen_by"] = source_id
        source["cat_frozen_target_id"] = effect_target_id
        await save_player(effect_target)
        await save_player(source)
        return True

    if source_talisman == "butterfly":
        if effect_target_id == source_id:
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя направить способность на её источник"
            )
            return False

        effect_target["ability_used"] = False
        effect_target["ability_used_at"] = None
        await save_player(effect_target)
        return True

    if source_talisman == "peacock":
        source["peacock_target_id"] = target_id
        source["peacock_until"] = current_time + PEACOCK_CHAIN_SECONDS
        await save_player(source)
        return True

    if source_talisman == "ladybug":
        active_swap = find_active_swap_sync(target_id)
        if active_swap:
            restore_swap_sync(int(active_swap["swap_id"]))
            direct_target = await get_player(target_id)
            effect_target = await resolve_effect_target(direct_target)

        if normalize_talisman(direct_target.get("talisman")) == "black_cat":
            await cancel_cat_freeze(direct_target)

        if effect_target.get("frozen_by"):
            await cancel_current_freeze(effect_target)

        return True

    await update.message.reply_text(
        "🐝 Талисман не использован!\n"
        "🎲 Не удалось определить способность источника"
    )
    return False


async def use_bee_power(
    update: Update,
    player: dict,
    selected_player: dict,
    chat_id: int,
) -> None:
    bee_user_id = int(player["user_id"])
    selected_id = int(selected_player["user_id"])

    if update.effective_chat.type not in {"group", "supergroup"}:
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Пчелу можно использовать только в групповом чате"
        )
        return

    source_id = player.get("bee_pending_source_id")

    if source_id is None:
        if selected_id == bee_user_id:
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя выбрать себя источником силы"
            )
            return

        source_talisman = normalize_talisman(selected_player.get("talisman"))

        if source_talisman == "bee":
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 Пчела не может перехватить ход другой Пчелы"
            )
            return

        if is_frozen(selected_player) or ability_time_left(selected_player) > 0:
            await update.message.reply_text(
                "🐝 Талисман не использован!\n"
                "🎲 У игрока недостаточно ходов, "
                "чтобы воспользоваться его способностью."
            )
            return

        player["bee_pending_source_id"] = selected_id
        player["bee_pending_source_talisman"] = source_talisman
        player["bee_pending_chat_id"] = int(chat_id)
        await save_player(player)

        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Ответь на сообщение другого игрока, "
            "чтобы использовать способность."
        )
        return

    if player.get("bee_pending_chat_id") != int(chat_id):
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Выбери цель в том же чате, где выбрала источник"
        )
        return

    source_id = int(source_id)
    if selected_id == source_id:
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Выбери другого игрока, на кого применить силу"
        )
        return

    if selected_id == bee_user_id:
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Нельзя направить перехваченную силу на себя"
        )
        return

    source = await get_player(source_id)
    current_source_talisman = normalize_talisman(source.get("talisman"))

    if current_source_talisman != player.get("bee_pending_source_talisman"):
        clear_bee_pending_source(player)
        await save_player(player)
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 Талисман выбранного источника изменился. "
            "Выбери источник силы заново."
        )
        return

    if (
        is_frozen(source)
        or ability_time_left(source) > 0
        or current_source_talisman == "bee"
    ):
        clear_bee_pending_source(player)
        await save_player(player)
        await update.message.reply_text(
            "🐝 Талисман не использован!\n"
            "🎲 У игрока недостаточно ходов, "
            "чтобы воспользоваться его способностью."
        )
        return

    success = await apply_borrowed_power(update, source, selected_player)
    if not success:
        return

    source = await get_player(source_id)
    player = await get_player(bee_user_id)
    clear_bee_pending_source(player)

    mark_ability_used(source)
    mark_ability_used(player)
    grant_miracle_stones(player)
    await save_player(source)
    await save_player(player)

    await update.message.reply_text(
        "🐝 Талисман использован!\n"
        "🎲 Способность: Перехватываешь чужую силу "
        "и направляешь её на другую цель."
    )


# =========================================================
# /POWER
# =========================================================

async def power(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None:
        return

    if message.chat.type in {"group", "supergroup"}:
        if update.effective_user is not None:
            remember_chat_member_sync(message.chat_id, update.effective_user)

    player = await get_player(
        update.effective_user.id,
        update.effective_user.username,
    )

    if is_frozen(player):
        await reply_frozen(update, player)
        return

    if ability_time_left(player) > 0:
        await reply_already_used(update, player)
        return

    reply = message.reply_to_message
    if reply is None or reply.from_user is None:
        await reply_not_used(update, player)
        return

    target_user = reply.from_user
    if target_user.is_bot:
        await reply_not_used(update, player)
        return

    if message.chat.type in {"group", "supergroup"}:
        remember_chat_member_sync(message.chat_id, target_user)

    direct_target = await get_player(target_user.id, target_user.username)
    talisman = normalize_talisman(player.get("talisman"))

    if target_user.id == player["user_id"]:
        await message.reply_text(
            f"{talisman_emoji(player)} Талисман не использован!\n"
            "🎲 Нельзя использовать способность на себя"
        )
        return

    if talisman == "fox":
        await use_fox_power(update, player, direct_target, message.chat_id)
        return

    if talisman == "bee":
        await use_bee_power(update, player, direct_target, message.chat_id)
        return

    effect_target = await resolve_effect_target(direct_target)
    current_time = now()

    # =====================================================
    # БОЖЬЯ КОРОВКА
    # =====================================================

    if talisman == "ladybug":
        active_swap = find_active_swap_sync(direct_target["user_id"])

        if active_swap:
            restore_swap_sync(int(active_swap["swap_id"]))
            direct_target = await get_player(
                target_user.id,
                target_user.username,
            )
            effect_target = await resolve_effect_target(direct_target)

        if normalize_talisman(direct_target.get("talisman")) == "black_cat":
            await cancel_cat_freeze(direct_target)

        if effect_target.get("frozen_by"):
            await cancel_current_freeze(effect_target)

        player = await get_player(player["user_id"])
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await message.reply_text(
            "🐞 Талисман использован!\n"
            "🎲 Способность: Отменяешь действие игрока"
        )
        return

    # =====================================================
    # ЧЁРНЫЙ КОТ
    # =====================================================

    if talisman == "black_cat":
        if effect_target["user_id"] == player["user_id"]:
            await reply_not_used(update, player)
            return

        effect_target["frozen_until"] = current_time + FREEZE_DURATION_SECONDS
        effect_target["frozen_by"] = player["user_id"]
        await save_player(effect_target)

        player = await get_player(player["user_id"])
        player["cat_frozen_target_id"] = effect_target["user_id"]
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await message.reply_text(
            "🐈‍⬛ Талисман использован!\n"
            "🎲 Способность: Заморозка игрока на 12 часов"
        )
        return

    # =====================================================
    # БРАЖНИК
    # =====================================================

    if talisman == "butterfly":
        if effect_target["user_id"] == player["user_id"]:
            await reply_not_used(update, player)
            return

        effect_target["ability_used"] = False
        effect_target["ability_used_at"] = None
        await save_player(effect_target)

        player = await get_player(player["user_id"])
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await message.reply_text(
            "🦋 Талисман использован!\n"
            "🎲 Способность: Обнуляешь перезарядку силы игрока."
        )
        return

    # =====================================================
    # ПАВЛИН
    # =====================================================

    if talisman == "peacock":
        player["peacock_target_id"] = direct_target["user_id"]
        player["peacock_until"] = current_time + PEACOCK_CHAIN_SECONDS

        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await message.reply_text(
            "🦚 Талисман использован!\n"
            "🎲 Способность: Создаёшь цепь "
            "с игроком на 12 часов"
        )
        return


# =========================================================
# СМЕНА ТАЛИСМАНА
# =========================================================

async def change_talisman(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    player = await get_player(query.from_user.id)

    active_swap = find_active_swap_sync(player["user_id"])

    if active_swap:
        await query.answer(
            "🦊 Талисманы временно поменяны местами. "
            "Подожди окончания обмена!",
            show_alert=True,
        )
        return

    last_change = player.get("last_talisman_change_at")

    if last_change is not None:
        elapsed = now() - float(last_change)
        if elapsed < TALISMAN_CHANGE_COOLDOWN_SECONDS:
            await query.answer(
                "⏳ Менять талисман можно раз в 24 часа!",
                show_alert=True,
            )
            return

    current_talisman = normalize_talisman(player.get("talisman"))

    choices = [
        talisman
        for talisman in TALISMANS
        if talisman != current_talisman
    ]

    new_talisman = random.choice(choices)

    player["talisman"] = new_talisman
    player["last_talisman_change_at"] = now()
    player["fox_pending_first_id"] = None

    await save_player(player)

    emoji = TALISMANS[new_talisman]["emoji"]
    alert_text = (
        f"{emoji} Талисман изменён.\n"
        "⏳ Следующая смена через 24 часа!"
    )

    await query.answer(alert_text, show_alert=True)

    try:
        await query.edit_message_text(
            profile_text(player),
            reply_markup=profile_keyboard(),
        )
    except Exception:
        logger.info(
            "Не удалось обновить сообщение профиля после смены."
        )


# =========================================================
# МАГАЗИН
# =========================================================

async def open_shop(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await update.callback_query.answer(
        "🛒 Магазин будет доступен в следующем обновлении!",
        show_alert=True,
    )


async def reset_ability_cooldown(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    _, _, owner_id_text = query.data.partition(":")

    try:
        owner_id = int(owner_id_text)
    except ValueError:
        await query.answer(
            "⚠️ Кнопка сброса недействительна.",
            show_alert=True,
        )
        return

    if query.from_user.id != owner_id:
        await query.answer(
            "Эта кнопка сброса предназначена другому игроку.",
            show_alert=True,
        )
        return

    player = await get_player(
        query.from_user.id,
        query.from_user.username,
    )

    if ability_time_left(player) <= 0:
        await query.answer(
            "⌛️ Способность уже готова к активации!",
            show_alert=True,
        )
        return

    last_reset = player.get("last_cooldown_reset_at")
    if last_reset is not None:
        elapsed = now() - float(last_reset)
        if elapsed < MIRACLE_STONE_RESET_COOLDOWN_SECONDS:
            await query.answer(
                "⏳ Сбрасывать перезарядку можно раз в день!",
                show_alert=True,
            )
            return

    stones = int(player.get("miracle_stones", 0))
    if stones < MIRACLE_STONE_RESET_COST:
        await query.answer(
            "✨ Недостаточно камней чудес!\n"
            f"Нужно: {MIRACLE_STONE_RESET_COST}. "
            f"У тебя: {stones}.",
            show_alert=True,
        )
        return

    player["miracle_stones"] = stones - MIRACLE_STONE_RESET_COST
    player["ability_used"] = False
    player["ability_used_at"] = None
    player["last_cooldown_reset_at"] = now()
    await save_player(player)

    await query.answer(
        "✨ Перезарядка сброшена! "
        "Способность готова к активации.",
        show_alert=True,
    )

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        logger.info(
            "Не удалось убрать кнопку сброса перезарядки."
        )


# =========================================================
# ОБРАБОТКА КНОПОК
# =========================================================

async def callback_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query

    if query.data == "change_talisman":
        await change_talisman(update, context)
        return

    if query.data == "shop":
        await open_shop(update, context)
        return

    if query.data.startswith("reset_cooldown:"):
        await reset_ability_cooldown(update, context)
        return

    await query.answer()


# =========================================================
# FLASK ДЛЯ HEALTH CHECK
# =========================================================

flask_app = Flask(__name__)


@flask_app.route("/")
def health():
    return "Miraculous Bot is running!"


def run_flask() -> None:
    port = int(os.getenv("PORT", "10000"))

    flask_app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
    )


# =========================================================
# ЗАПУСК
# =========================================================

def main() -> None:
    if not TOKEN:
        raise RuntimeError("Не найден TELEGRAM_BOT_TOKEN")

    init_db()

    application = (
        Application
        .builder()
        .token(TOKEN)
        .build()
    )

    # Команды.
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("power", power))

    # Кнопки.
    application.add_handler(CallbackQueryHandler(callback_handler))

    # 🔧 Трекинг участников групповых чатов (для Лисицы).
    # Только не-команды и только текст/подписи, чтобы не мешать /power.
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS
            & ~filters.COMMAND
            & (filters.TEXT | filters.CAPTION),
            track_chat_participants,
        )
    )

    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    application.run_polling()


if __name__ == "__main__":
    main()