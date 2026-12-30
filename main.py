import asyncio
import html
import logging
import os
import random
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from flask import Flask
from pymongo import AsyncMongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# =========================================================
# НАСТРОЙКИ
# =========================================================

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

# Строка подключения к MongoDB берётся ТОЛЬКО из переменной окружения.
# Не вписывай пароль прямо в код.
MONGO_URL = os.getenv("MONGO_URL")

# Telegram ID администратора (число) — тоже из переменной окружения.
# Если не задан, админ-панель выключена.
def _read_admin_id() -> int:
    try:
        return int((os.getenv("ADMIN_ID") or "0").strip() or 0)
    except ValueError:
        return 0


ADMIN_ID = _read_admin_id()

# Имя базы и названия коллекций ("папок") — прямо в коде.
# База отдельная от старой игры (sheep_farm), чтобы данные не смешались.
# Можно поменять названия на свои — Mongo создаст их сама при первой записи.
MONGO_DB_NAME = "miraculous_game"

COL_PLAYERS = "players"
COL_FOX_SWAPS = "fox_swaps"
COL_CHAT_MEMBERS = "chat_members"
COL_TREE_EVENTS = "tree_events"
COL_TREE_PARTICIPANTS = "tree_participants"
COL_CHATS = "chats"
COL_TREE_PLAYERS = "tree_players"
COL_EVENT_PLAYERS = "event_players"
COL_SNOW_TOKENS = "snow_tokens"

ABILITY_COOLDOWN_SECONDS = 12 * 60 * 60
TALISMAN_CHANGE_COOLDOWN_SECONDS = 24 * 60 * 60
FREEZE_DURATION_SECONDS = 12 * 60 * 60
PEACOCK_CHAIN_SECONDS = 12 * 60 * 60
FOX_SWAP_SECONDS = 12 * 60 * 60
MIRACLE_STONE_RESET_COST = 25
MIRACLE_STONE_RESET_COOLDOWN_SECONDS = 24 * 60 * 60

# 🎄 Новогодний ивент.
TREE_GOAL = 100
TREE_TOY_COOLDOWN_SECONDS = 4 * 60 * 60
TREE_REWARD_STONES = 25

# 🐢 Панцирь Черепахи.
# ❄️ Зимний ивент: снежинки и ящики
CRATE_COST = 12
CRATE_PITY = 12
SNOW_PER_DAY = 6
CRATE_SNOW_RANGE = (5, 15)
CRATE_STONES_RANGE = (1, 15)

# Шансы ящика (игрокам не показываются).
CRATE_WEIGHTS = [
    ("empty", 50),
    ("snow", 25),
    ("stones", 20),
    ("goat", 5),
]

# Снежинки обновляются в 00:00 по Москве (в России нет перехода на летнее время).
MSK = timezone(timedelta(hours=3))

# Шанс, что под ответом бота появится снежинка (не больше 6 в день на игрока).
SNOW_SPAWN_CHANCE = 0.25

SHIELD_DURATION_SECONDS = 12 * 60 * 60
SHIELD_MAX_ABSORBS = 3
SHIELD_BREAK_FREEZE_SECONDS = 6 * 60 * 60


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

logger = logging.getLogger(__name__)

# Библиотека httpx пишет в логи полный адрес запросов к Telegram,
# а в нём лежит токен бота. Прячем эти строки.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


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
    "turtle": {
        "name": "Черепаха",
        "emoji": "🐢",
        "ability": (
            "Создаёшь панцирь, который действует 12 часов "
            "(поглощает не больше 3 атак)"
        ),
    },
    "goat": {
        "name": "Козочка",
        "emoji": "🐐",
        "ability": (
            "Забираешь все негативные эффекты у одного игрока "
            "и передаёшь их другому с тем же оставшимся временем"
        ),
    },
}

FIRST_TALISMAN = "ladybug"


# =========================================================
# MONGODB
# =========================================================
#
# Коллекции:
#   players           — _id = user_id, остальные поля = данные игрока
#   fox_swaps         — временные обмены талисманов Лисицы
#   chat_members      — кого бот видел в групповых чатах
#   tree_events       — _id = chat_id, toys, completed
#   tree_participants — chat_id + user_id, toys_hung (участие в чате)
#   tree_players      — _id = user_id: last_decorated_at (общий кулдаун
#                       во всех чатах) и reward_claimed (награда за ёлку
#                       выдаётся игроку один раз, независимо от чата)
#   event_players     — _id = user_id: snowflakes, crates_opened,
#                       goat_unlocked, snow_day, snow_spawned,
#                       snow_collected
#   snow_tokens       — одноразовые снежинки: _id = токен, user_id, day, used

mongo_client: Optional[AsyncMongoClient] = None
mongo_db = None


def players_col():
    return mongo_db[COL_PLAYERS]


def fox_swaps_col():
    return mongo_db[COL_FOX_SWAPS]


def chat_members_col():
    return mongo_db[COL_CHAT_MEMBERS]


def tree_events_col():
    return mongo_db[COL_TREE_EVENTS]


def tree_participants_col():
    return mongo_db[COL_TREE_PARTICIPANTS]


def chats_col():
    return mongo_db[COL_CHATS]


def tree_players_col():
    return mongo_db[COL_TREE_PLAYERS]


def event_players_col():
    return mongo_db[COL_EVENT_PLAYERS]


def snow_tokens_col():
    return mongo_db[COL_SNOW_TOKENS]


async def migrate_tree_players() -> None:
    """
    Переносит старые данные ёлки (они хранились по чатам) в общую
    коллекцию игроков: последнее украшение и получение награды.
    Без этого игроки, уже получившие награду в одном чате, могли бы
    получить её ещё раз в другом. Повторный запуск ничего не ломает.
    """
    try:
        cursor = await tree_participants_col().aggregate(
            [
                {
                    "$group": {
                        "_id": "$user_id",
                        "last": {"$max": "$last_decorated_at"},
                        "claimed": {
                            "$max": {
                                "$cond": [
                                    {"$eq": ["$reward_claimed", True]},
                                    1,
                                    0,
                                ]
                            }
                        },
                    }
                }
            ]
        )
        rows = await cursor.to_list(length=None)

        for row in rows:
            user_id = row.get("_id")
            if user_id is None:
                continue

            if row.get("last") is not None:
                await tree_players_col().update_one(
                    {"_id": user_id},
                    {"$max": {"last_decorated_at": row["last"]}},
                    upsert=True,
                )

            if row.get("claimed"):
                await tree_players_col().update_one(
                    {"_id": user_id},
                    {"$set": {"reward_claimed": True}},
                    upsert=True,
                )
    except Exception:
        logger.exception("Не удалось перенести данные ёлки.")


async def init_db() -> None:
    global mongo_client, mongo_db

    mongo_client = AsyncMongoClient(MONGO_URL)
    mongo_db = mongo_client[MONGO_DB_NAME]

    # Ранняя проверка подключения: если строка неверна — упадём сразу.
    await mongo_client.admin.command("ping")

    await fox_swaps_col().create_index(
        [("first_user_id", 1), ("active", 1)]
    )
    await fox_swaps_col().create_index(
        [("second_user_id", 1), ("active", 1)]
    )
    await chat_members_col().create_index(
        [("chat_id", 1), ("user_id", 1)],
        unique=True,
    )
    await tree_participants_col().create_index(
        [("chat_id", 1), ("user_id", 1)],
        unique=True,
    )

    await migrate_tree_players()

    try:
        await snow_tokens_col().delete_many({"day": {"$ne": snow_day()}})
    except Exception:
        logger.exception("Не удалось очистить старые снежинки.")

    logger.info("MongoDB подключена, база: %s", MONGO_DB_NAME)


async def close_db() -> None:
    if mongo_client is not None:
        await mongo_client.close()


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
        "shield_until": None,
        "shield_charges": 0,
        "goat_pending_source_id": None,
        "goat_pending_chat_id": None,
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

        "turtle": "turtle",
        "Черепаха": "turtle",

        "goat": "goat",
        "Козочка": "goat",
        "Козлик": "goat",
        "Коза": "goat",
    }
    return aliases.get(value, FIRST_TALISMAN)


async def save_player(player: dict) -> None:
    document = dict(player)
    document["_id"] = int(player["user_id"])

    await players_col().replace_one(
        {"_id": document["_id"]},
        document,
        upsert=True,
    )


# ---------------------------------------------------------
# Обмены Лисицы
# ---------------------------------------------------------

async def restore_swap(swap_id) -> None:
    # Атомарно «забираем» обмен: восстановить его сможет только один вызов.
    swap = await fox_swaps_col().find_one_and_update(
        {"_id": swap_id, "active": True},
        {"$set": {"active": False}},
    )

    if swap is None:
        return

    players_to_restore = [
        (int(swap["first_user_id"]), swap["first_original_talisman"]),
        (int(swap["second_user_id"]), swap["second_original_talisman"]),
    ]

    for user_id, original_talisman in players_to_restore:
        await players_col().update_one(
            {"_id": user_id},
            {"$set": {"talisman": normalize_talisman(original_talisman)}},
        )


async def expire_player_swaps(user_id: int) -> None:
    cursor = fox_swaps_col().find(
        {
            "active": True,
            "expires_at": {"$lte": time.time()},
            "$or": [
                {"first_user_id": user_id},
                {"second_user_id": user_id},
            ],
        },
        {"_id": 1},
    )
    rows = await cursor.to_list(length=None)

    for row in rows:
        await restore_swap(row["_id"])


async def find_active_swap(user_id: int) -> Optional[dict]:
    await expire_player_swaps(user_id)

    return await fox_swaps_col().find_one(
        {
            "active": True,
            "expires_at": {"$gt": time.time()},
            "$or": [
                {"first_user_id": user_id},
                {"second_user_id": user_id},
            ],
        }
    )


async def create_fox_swap(first_user_id: int, second_user_id: int) -> bool:
    if first_user_id == second_user_id:
        return False

    await expire_player_swaps(first_user_id)
    await expire_player_swaps(second_user_id)

    existing = await fox_swaps_col().find_one(
        {
            "active": True,
            "expires_at": {"$gt": time.time()},
            "$or": [
                {"first_user_id": {"$in": [first_user_id, second_user_id]}},
                {"second_user_id": {"$in": [first_user_id, second_user_id]}},
            ],
        }
    )

    if existing is not None:
        return False

    first_player = await players_col().find_one({"_id": first_user_id})
    second_player = await players_col().find_one({"_id": second_user_id})

    if first_player is None or second_player is None:
        return False

    first_original = normalize_talisman(first_player.get("talisman"))
    second_original = normalize_talisman(second_player.get("talisman"))

    # 🔒 Запрет обмена одинаковыми талисманами.
    if first_original == second_original:
        return False

    await fox_swaps_col().insert_one(
        {
            "first_user_id": first_user_id,
            "second_user_id": second_user_id,
            "first_original_talisman": first_original,
            "second_original_talisman": second_original,
            "expires_at": time.time() + FOX_SWAP_SECONDS,
            "active": True,
        }
    )

    await players_col().update_one(
        {"_id": first_user_id},
        {"$set": {"talisman": second_original}},
    )
    await players_col().update_one(
        {"_id": second_user_id},
        {"$set": {"talisman": first_original}},
    )

    return True


# ---------------------------------------------------------
# Игроки
# ---------------------------------------------------------

async def get_player(user_id: int, username: Optional[str] = None) -> dict:
    await expire_player_swaps(user_id)

    document = await players_col().find_one({"_id": user_id})

    if document is None:
        player = default_player(user_id, username)
        player["last_talisman_change_at"] = time.time()
        await save_player(player)
        return player

    player = dict(document)
    player.pop("_id", None)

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
        await save_player(player)

    return player


async def remember_chat_member(chat_id: int, user) -> None:
    if chat_id is None or user is None or getattr(user, "is_bot", True):
        return

    await chat_members_col().update_one(
        {"chat_id": chat_id, "user_id": user.id},
        {
            "$set": {
                "username": user.username,
                "last_seen_at": time.time(),
            }
        },
        upsert=True,
    )

    await get_player(user.id, user.username)


async def random_chat_member(
    chat_id: int,
    excluded_user_ids: set[int],
    skip_shielded: bool = False,
) -> Optional[dict]:
    cursor = chat_members_col().find(
        {"chat_id": chat_id},
        {"user_id": 1},
    )
    rows = await cursor.to_list(length=None)

    candidates = []
    for row in rows:
        user_id = int(row["user_id"])
        if user_id in excluded_user_ids:
            continue
        if await find_active_swap(user_id):
            continue
        if skip_shielded:
            shield_doc = await players_col().find_one(
                {"_id": user_id},
                {"shield_until": 1, "shield_charges": 1},
            )
            if shield_doc and has_shield(shield_doc):
                continue
        candidates.append(user_id)

    if not candidates:
        return None

    return await get_player(random.choice(candidates))


async def track_chat_participants(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None or message.chat.type not in {"group", "supergroup"}:
        return

    if message.from_user is not None:
        await remember_chat_member(message.chat_id, message.from_user)

    replied_message = message.reply_to_message
    if replied_message and replied_message.from_user is not None:
        await remember_chat_member(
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


BOT_USERNAME: Optional[str] = None


def snow_day() -> str:
    return datetime.now(MSK).strftime("%Y%m%d")


async def maybe_spawn_snow(user_id: int) -> Optional[str]:
    """
    С шансом создаёт одноразовую снежинку для игрока и возвращает её токен.
    Больше 6 снежинок в день на игрока не появляется.
    """
    if random.random() >= SNOW_SPAWN_CHANCE:
        return None

    day = snow_day()
    col = event_players_col()

    # Новый день — обнуляем счётчики (атомарно, дубль _id означает «уже сегодня»).
    try:
        await col.update_one(
            {"_id": user_id, "snow_day": {"$ne": day}},
            {"$set": {"snow_day": day, "snow_spawned": 0, "snow_collected": 0}},
            upsert=True,
        )
    except DuplicateKeyError:
        pass

    slot = await col.find_one_and_update(
        {"_id": user_id, "snow_day": day, "snow_spawned": {"$lt": SNOW_PER_DAY}},
        {"$inc": {"snow_spawned": 1}},
    )
    if slot is None:
        return None

    token = secrets.token_urlsafe(8)
    await snow_tokens_col().insert_one(
        {"_id": token, "user_id": user_id, "day": day, "used": False}
    )
    return token


async def snow_reply(update: Update, text: str, **kwargs):
    """reply_text, к которому иногда прикрепляется кликабельная снежинка ❄️."""
    message = update.message
    user = update.effective_user

    if user is not None and BOT_USERNAME and "parse_mode" not in kwargs:
        try:
            token = await maybe_spawn_snow(user.id)
        except Exception:
            logger.exception("Не удалось создать снежинку.")
            token = None

        if token:
            link = f"https://t.me/{BOT_USERNAME}?start=snow_{token}"
            text = html.escape(text) + f'\n\n<a href="{link}">❄️</a>'
            kwargs["parse_mode"] = "HTML"

    return await message.reply_text(text, **kwargs)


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


# ---------------------------------------------------------
# 🐢 Панцирь Черепахи
# ---------------------------------------------------------

def has_shield(player: dict) -> bool:
    shield_until = player.get("shield_until")
    charges = int(player.get("shield_charges") or 0)

    if not shield_until or charges <= 0:
        return False

    return now() < float(shield_until)


def clear_shield(player: dict) -> None:
    player["shield_until"] = None
    player["shield_charges"] = 0


async def absorb_attack(target: dict) -> Optional[dict]:
    """
    Если у цели есть панцирь — поглощает одну атаку и возвращает
    {"remaining": сколько ещё поглощений, "broken": разбит ли панцирь}.
    Если панциря нет — возвращает None.
    """
    if not has_shield(target):
        return None

    charges = int(target.get("shield_charges") or 0) - 1
    broken = charges <= 0

    if broken:
        clear_shield(target)
    else:
        target["shield_charges"] = charges

    await save_player(target)

    return {"remaining": max(0, charges), "broken": broken}


def absorbed_text(emoji: str, absorbed: dict) -> str:
    if absorbed["broken"]:
        tail = "💥 Панцирь разбит и больше не защищает"
    else:
        tail = f"🛡 Осталось поглощений: {absorbed['remaining']}"

    return (
        f"{emoji} Талисман использован!\n"
        "🐢 Панцирь поглотил атаку — способность потрачена впустую\n"
        f"{tail}"
    )


async def finish_absorbed_attack(
    update: Update,
    attacker_id: int,
    emoji: str,
    absorbed: dict,
) -> None:
    """Способность атакующего тратится, камней и эффекта нет."""
    attacker = await get_player(attacker_id)
    mark_ability_used(attacker)
    await save_player(attacker)

    await snow_reply(update, absorbed_text(emoji, absorbed))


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
            f"💎 Камни чудес: {stones}\n"
            "⏳ Следующая способность через: "
            f"{format_timer(remaining)}"
        )

    return (
        f"{emoji} Талисман: Готов к активации\n"
        f"💎 Камни чудес: {stones}\n"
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
        await snow_reply(update, 
            text,
            reply_markup=profile_keyboard(),
        )


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    args = context.args or []

    if args and args[0].startswith("snow_") and update.message:
        await collect_snowflake_command(update, args[0])
        return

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
    await snow_reply(update, 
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
    await snow_reply(update, 
        f"{talisman_emoji(player)} Талисман не использован!\n"
        "🎲 Ответь командой в ответ на сообщение игрока"
    )


async def reply_frozen(
    update: Update,
    player: dict,
) -> None:
    await snow_reply(update, 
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
        await snow_reply(update, 
            "🦊 Талисман не использован!\n"
            "🎲 Лисицу можно использовать только в групповом чате"
        )
        return

    if await find_active_swap(first_id):
        await snow_reply(update, 
            "🦊 Талисман не использован!\n"
            "🎲 Этот игрок уже участвует во временном обмене"
        )
        return

    # 🔒 Проверка на одинаковые талисманы (первый выбор Лисицы).
    if normalize_talisman(player.get("talisman")) == \
       normalize_talisman(selected_player.get("talisman")):
        await snow_reply(update, 
            "🦊 Талисман не использован!\n"
            "🎲 У вас одинаковые талисманы — обмен бессмысленен"
        )
        return

    second_player = await random_chat_member(
        chat_id,
        {fox_user_id, first_id},
        skip_shielded=True,
    )

    if second_player is None:
        await snow_reply(update, 
            "🦊 Талисман не использован!\n"
            "🎲 Не нашёл второго игрока для обмена. "
            "Бот выбирает среди людей, чьи сообщения видел в этом чате."
        )
        return

    # 🔒 Проверка на одинаковые талисманы (случайный второй игрок).
    if normalize_talisman(selected_player.get("talisman")) == \
       normalize_talisman(second_player.get("talisman")):
        await snow_reply(update, 
            "🦊 Талисман не использован!\n"
            "🎲 Подходящая пара не нашлась: "
            "у случайного второго игрока такой же талисман"
        )
        return

    # 🐢 Панцирь цели поглощает обмен.
    absorbed = await absorb_attack(selected_player)
    if absorbed:
        await finish_absorbed_attack(update, fox_user_id, "🦊", absorbed)
        return

    success = await create_fox_swap(first_id, int(second_player["user_id"]))
    if not success:
        await snow_reply(update, 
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

    await snow_reply(update, 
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
) -> str:
    """
    Возвращает статус:
      "ok"            — способность сработала;
      "shield_broken" — Кот разрушил панцирь цели;
      "absorbed"      — панцирь цели поглотил атаку;
      "failed"        — способность не сработала (причина уже в чате).
    """
    source_talisman = normalize_talisman(source.get("talisman"))
    source_id = int(source["user_id"])
    target_id = int(direct_target["user_id"])

    if source_talisman == "bee":
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Пчела не может перехватить ход другой Пчелы"
        )
        return "failed"

    if source_talisman == "fox":
        if await find_active_swap(source_id):
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Источник силы уже участвует в обмене талисманов"
            )
            return "failed"

        if await find_active_swap(target_id):
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Выбранная цель уже участвует в обмене талисманов"
            )
            return "failed"

        # 🔒 Проверка на одинаковые талисманы источника и цели.
        source_current = await get_player(source_id)
        if normalize_talisman(source_current.get("talisman")) == \
           normalize_talisman(direct_target.get("talisman")):
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 У источника и цели одинаковые талисманы — "
                "обмен бессмысленен"
            )
            return "failed"

        # 🐢 Панцирь цели поглощает обмен.
        absorbed = await absorb_attack(direct_target)
        if absorbed:
            await snow_reply(update, absorbed_text("🐝", absorbed))
            return "absorbed"

        if not await create_fox_swap(source_id, target_id):
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Не удалось поменять талисманы источника и цели"
            )
            return "failed"

        return "ok"

    effect_target = await resolve_effect_target(direct_target)
    effect_target_id = int(effect_target["user_id"])
    current_time = now()

    if source_talisman == "black_cat":
        if effect_target_id == source_id:
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя направить способность на её источник"
            )
            return "failed"

        freeze_seconds = FREEZE_DURATION_SECONDS
        shield_broken = False

        # 🐢 Кот разрушает панцирь целиком, но заморозка короче.
        if has_shield(effect_target):
            clear_shield(effect_target)
            freeze_seconds = SHIELD_BREAK_FREEZE_SECONDS
            shield_broken = True

        effect_target["frozen_until"] = current_time + freeze_seconds
        effect_target["frozen_by"] = source_id
        source["cat_frozen_target_id"] = effect_target_id
        await save_player(effect_target)
        await save_player(source)
        return "shield_broken" if shield_broken else "ok"

    if source_talisman == "butterfly":
        if effect_target_id == source_id:
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя направить способность на её источник"
            )
            return "failed"

        # 🐢 Панцирь цели поглощает атаку.
        absorbed = await absorb_attack(effect_target)
        if absorbed:
            await snow_reply(update, absorbed_text("🐝", absorbed))
            return "absorbed"

        effect_target["ability_used"] = False
        effect_target["ability_used_at"] = None
        await save_player(effect_target)
        return "ok"

    if source_talisman == "peacock":
        # 🐢 Панцирь цели поглощает цепь.
        absorbed = await absorb_attack(direct_target)
        if absorbed:
            await snow_reply(update, absorbed_text("🐝", absorbed))
            return "absorbed"

        source["peacock_target_id"] = target_id
        source["peacock_until"] = current_time + PEACOCK_CHAIN_SECONDS
        await save_player(source)
        return "ok"

    if source_talisman == "ladybug":
        active_swap = await find_active_swap(target_id)
        if active_swap:
            await restore_swap(active_swap["_id"])
            direct_target = await get_player(target_id)
            effect_target = await resolve_effect_target(direct_target)

        if normalize_talisman(direct_target.get("talisman")) == "black_cat":
            await cancel_cat_freeze(direct_target)

        if effect_target.get("frozen_by"):
            await cancel_current_freeze(effect_target)

        return "ok"

    if source_talisman == "turtle":
        direct_target["shield_until"] = current_time + SHIELD_DURATION_SECONDS
        direct_target["shield_charges"] = SHIELD_MAX_ABSORBS
        await save_player(direct_target)
        return "ok"

    await snow_reply(update, 
        "🐝 Талисман не использован!\n"
        "🎲 Не удалось определить способность источника"
    )
    return "failed"


async def use_bee_power(
    update: Update,
    player: dict,
    selected_player: dict,
    chat_id: int,
) -> None:
    bee_user_id = int(player["user_id"])
    selected_id = int(selected_player["user_id"])

    if update.effective_chat.type not in {"group", "supergroup"}:
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Пчелу можно использовать только в групповом чате"
        )
        return

    source_id = player.get("bee_pending_source_id")

    if source_id is None:
        if selected_id == bee_user_id:
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Нельзя выбрать себя источником силы"
            )
            return

        source_talisman = normalize_talisman(selected_player.get("talisman"))

        if source_talisman == "bee":
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Пчела не может перехватить ход другой Пчелы"
            )
            return

        if source_talisman == "goat":
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 Пчела не может перехватить силу Козочки"
            )
            return

        if is_frozen(selected_player) or ability_time_left(selected_player) > 0:
            await snow_reply(update, 
                "🐝 Талисман не использован!\n"
                "🎲 У игрока недостаточно ходов, "
                "чтобы воспользоваться его способностью."
            )
            return

        player["bee_pending_source_id"] = selected_id
        player["bee_pending_source_talisman"] = source_talisman
        player["bee_pending_chat_id"] = int(chat_id)
        await save_player(player)

        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Ответь на сообщение другого игрока, "
            "чтобы использовать способность."
        )
        return

    if player.get("bee_pending_chat_id") != int(chat_id):
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Выбери цель в том же чате, где выбрала источник"
        )
        return

    source_id = int(source_id)
    if selected_id == source_id:
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Выбери другого игрока, на кого применить силу"
        )
        return

    if selected_id == bee_user_id:
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 Нельзя направить перехваченную силу на себя"
        )
        return

    source = await get_player(source_id)
    current_source_talisman = normalize_talisman(source.get("talisman"))

    if current_source_talisman != player.get("bee_pending_source_talisman"):
        clear_bee_pending_source(player)
        await save_player(player)
        await snow_reply(update, 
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
        await snow_reply(update, 
            "🐝 Талисман не использован!\n"
            "🎲 У игрока недостаточно ходов, "
            "чтобы воспользоваться его способностью."
        )
        return

    status = await apply_borrowed_power(update, source, selected_player)
    if status == "failed":
        return

    source = await get_player(source_id)
    player = await get_player(bee_user_id)
    clear_bee_pending_source(player)

    mark_ability_used(source)
    mark_ability_used(player)

    # 🐢 Поглощённая атака: способность потрачена, камней нет.
    if status != "absorbed":
        grant_miracle_stones(player)

    await save_player(source)
    await save_player(player)

    if status == "absorbed":
        return

    if status == "shield_broken":
        await snow_reply(update, 
            "🐝 Талисман использован!\n"
            "💥 Панцирь разрушен! Игрок заморожен "
            f"на {SHIELD_BREAK_FREEZE_SECONDS // 3600} часов"
        )
        return

    await snow_reply(update, 
        "🐝 Талисман использован!\n"
        "🎲 Способность: Перехватываешь чужую силу "
        "и направляешь её на другую цель."
    )


# =========================================================
# СПОСОБНОСТЬ КОЗОЧКИ
# =========================================================

def clear_goat_pending_source(player: dict) -> None:
    player["goat_pending_source_id"] = None
    player["goat_pending_chat_id"] = None


async def find_peacock_owners(target_id: int) -> list[dict]:
    """Павлины, чья цепь сейчас привязана к этому игроку."""
    cursor = players_col().find(
        {
            "peacock_target_id": int(target_id),
            "peacock_until": {"$gt": now()},
        }
    )
    documents = await cursor.to_list(length=None)

    owners = []
    for document in documents:
        owner = dict(document)
        owner.pop("_id", None)
        owners.append(owner)

    return owners


async def list_negative_effects(player: dict) -> dict:
    """Негативные эффекты на игроке: заморозка и цепь Павлина."""
    effects = {}

    if is_frozen(player):
        effects["freeze"] = True

    chains = await find_peacock_owners(int(player["user_id"]))
    if chains:
        effects["chain"] = chains

    return effects


async def transfer_effects(
    source_id: int,
    recipient_id: int,
    effects: dict,
) -> None:
    """Переносит эффекты с тем же оставшимся временем."""
    if "freeze" in effects:
        source = await get_player(source_id)
        recipient = await get_player(recipient_id)

        until = source.get("frozen_until")
        by = source.get("frozen_by")

        source["frozen_until"] = None
        source["frozen_by"] = None
        await save_player(source)

        if by is not None and int(by) == recipient_id:
            # Получатель сам заморозил игрока — заморозка просто спадает.
            new_until, new_by, new_cat_target = None, None, None
        else:
            new_until, new_by, new_cat_target = until, by, recipient_id

        recipient["frozen_until"] = new_until
        recipient["frozen_by"] = new_by
        await save_player(recipient)

        if by is not None:
            cat = await get_player(int(by))
            if cat.get("cat_frozen_target_id") == source_id:
                cat["cat_frozen_target_id"] = new_cat_target
                await save_player(cat)

    for chain in effects.get("chain", []):
        owner = await get_player(int(chain["user_id"]))
        if owner.get("peacock_target_id") != source_id:
            continue

        if int(owner["user_id"]) == recipient_id:
            owner["peacock_target_id"] = None
            owner["peacock_until"] = None
        else:
            owner["peacock_target_id"] = recipient_id

        await save_player(owner)


async def use_goat_power(
    update: Update,
    player: dict,
    selected_player: dict,
    chat_id: int,
) -> None:
    goat_id = int(player["user_id"])
    selected_id = int(selected_player["user_id"])

    if update.effective_chat.type not in {"group", "supergroup"}:
        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 Козочку можно использовать только в групповом чате"
        )
        return

    source_id = player.get("goat_pending_source_id")

    # Шаг 1: выбираем игрока, у которого заберём эффекты.
    if source_id is None:
        effects = await list_negative_effects(selected_player)

        if not effects:
            await snow_reply(update, 
                "🐐 Талисман не использован!\n"
                "🎲 У игрока нет негативных эффектов"
            )
            return

        player["goat_pending_source_id"] = selected_id
        player["goat_pending_chat_id"] = int(chat_id)
        await save_player(player)

        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 Ответь на сообщение другого игрока, "
            "чтобы передать ему эффекты."
        )
        return

    # Шаг 2: выбираем, кому передать.
    if player.get("goat_pending_chat_id") != int(chat_id):
        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 Выбери игрока в том же чате, где выбрала источник"
        )
        return

    source_id = int(source_id)

    if selected_id == source_id:
        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 Выбери другого игрока, кому передать эффекты"
        )
        return

    source = await get_player(source_id)
    effects = await list_negative_effects(source)

    if not effects:
        clear_goat_pending_source(player)
        await save_player(player)
        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 У игрока больше нет негативных эффектов"
        )
        return

    recipient_effects = await list_negative_effects(selected_player)

    if set(effects) & set(recipient_effects):
        await snow_reply(update, 
            "🐐 Талисман не использован!\n"
            "🎲 У этого игрока уже есть такой же эффект"
        )
        return

    # 🐢 Панцирь получателя поглощает передачу: эффекты остаются на месте.
    absorbed = await absorb_attack(selected_player)
    if absorbed:
        player = await get_player(goat_id)
        clear_goat_pending_source(player)
        await save_player(player)
        await finish_absorbed_attack(update, goat_id, "🐐", absorbed)
        return

    await transfer_effects(source_id, selected_id, effects)

    player = await get_player(goat_id)
    clear_goat_pending_source(player)
    mark_ability_used(player)
    grant_miracle_stones(player)
    await save_player(player)

    await snow_reply(update, 
        "🐐 Талисман использован!\n"
        "🎲 Способность: Забираешь все негативные эффекты "
        "у одного игрока и передаёшь их другому."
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
            await remember_chat_member(message.chat_id, update.effective_user)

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
        await remember_chat_member(message.chat_id, target_user)

    direct_target = await get_player(target_user.id, target_user.username)
    talisman = normalize_talisman(player.get("talisman"))

    if target_user.id == player["user_id"]:
        await snow_reply(update, 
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

    if talisman == "goat":
        await use_goat_power(update, player, direct_target, message.chat_id)
        return

    effect_target = await resolve_effect_target(direct_target)
    current_time = now()

    # =====================================================
    # БОЖЬЯ КОРОВКА
    # =====================================================

    if talisman == "ladybug":
        active_swap = await find_active_swap(direct_target["user_id"])

        if active_swap:
            await restore_swap(active_swap["_id"])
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

        await snow_reply(update, 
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

        freeze_seconds = FREEZE_DURATION_SECONDS
        shield_broken = False

        # 🐢 Кот разрушает панцирь целиком, но заморозка короче.
        if has_shield(effect_target):
            clear_shield(effect_target)
            freeze_seconds = SHIELD_BREAK_FREEZE_SECONDS
            shield_broken = True

        effect_target["frozen_until"] = current_time + freeze_seconds
        effect_target["frozen_by"] = player["user_id"]
        await save_player(effect_target)

        player = await get_player(player["user_id"])
        player["cat_frozen_target_id"] = effect_target["user_id"]
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        if shield_broken:
            await snow_reply(update, 
                "🐈‍⬛ Талисман использован!\n"
                "💥 Панцирь разрушен! Игрок заморожен "
                f"на {SHIELD_BREAK_FREEZE_SECONDS // 3600} часов"
            )
            return

        await snow_reply(update, 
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

        # 🐢 Панцирь цели поглощает атаку.
        absorbed = await absorb_attack(effect_target)
        if absorbed:
            await finish_absorbed_attack(
                update,
                player["user_id"],
                "🦋",
                absorbed,
            )
            return

        effect_target["ability_used"] = False
        effect_target["ability_used_at"] = None
        await save_player(effect_target)

        player = await get_player(player["user_id"])
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await snow_reply(update, 
            "🦋 Талисман использован!\n"
            "🎲 Способность: Обнуляешь перезарядку силы игрока."
        )
        return

    # =====================================================
    # ПАВЛИН
    # =====================================================

    if talisman == "peacock":
        # 🐢 Панцирь цели поглощает цепь.
        absorbed = await absorb_attack(direct_target)
        if absorbed:
            await finish_absorbed_attack(
                update,
                player["user_id"],
                "🦚",
                absorbed,
            )
            return

        player["peacock_target_id"] = direct_target["user_id"]
        player["peacock_until"] = current_time + PEACOCK_CHAIN_SECONDS

        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await snow_reply(update, 
            "🦚 Талисман использован!\n"
            "🎲 Способность: Создаёшь цепь "
            "с игроком на 12 часов"
        )
        return

    # =====================================================
    # ЧЕРЕПАХА
    # =====================================================

    if talisman == "turtle":
        direct_target["shield_until"] = current_time + SHIELD_DURATION_SECONDS
        direct_target["shield_charges"] = SHIELD_MAX_ABSORBS
        await save_player(direct_target)

        player = await get_player(player["user_id"])
        mark_ability_used(player)
        grant_miracle_stones(player)
        await save_player(player)

        await snow_reply(update, 
            "🐢 Талисман использован!\n"
            "🎲 Способность: Создаёшь панцирь, "
            "который действует 12 часов "
            "(поглощает не больше 3 атак)"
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

    active_swap = await find_active_swap(player["user_id"])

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
    goat_unlocked = await has_goat_stone(player["user_id"])

    choices = [
        talisman
        for talisman in TALISMANS
        if talisman != current_talisman
        and (talisman != "goat" or goat_unlocked)
    ]

    new_talisman = random.choice(choices)

    player["talisman"] = new_talisman
    player["last_talisman_change_at"] = now()
    player["fox_pending_first_id"] = None
    clear_goat_pending_source(player)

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
            "💎 Недостаточно камней чудес!\n"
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
# 🎄 НОВОГОДНИЙ ИВЕНТ: ЁЛКА
# =========================================================

def tree_text(toys: int) -> str:
    return (
        "🎄 Новогодняя ёлка\n"
        f"💫 Украшено: {toys} из {TREE_GOAL}"
    )


def tree_cooldown_phrase() -> str:
    hours = TREE_TOY_COOLDOWN_SECONDS // 3600
    return f"{hours} {_plural_ru(hours, 'час', 'часа', 'часов')}"


def tree_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "🤌🏻 Повесить игрушку",
                callback_data="tree_decorate",
            )
        ]]
    )


def tree_reward_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "🎁 Забрать награду",
                callback_data="tree_reward",
            )
        ]]
    )


def tree_reward_text() -> str:
    return (
        "🎄 Ваш чат украсил ёлку!\n"
        "❄️ Каждому, кто украшал ёлку, выдаётся по "
        f"{TREE_REWARD_STONES} камней чудес."
    )


def tree_is_finished(tree: dict) -> bool:
    return bool(tree.get("completed")) or int(tree.get("toys", 0)) >= TREE_GOAL


async def get_tree(chat_id: int) -> dict:
    try:
        await tree_events_col().update_one(
            {"_id": chat_id},
            {"$setOnInsert": {"toys": 0, "completed": False}},
            upsert=True,
        )
    except DuplicateKeyError:
        # Другой запрос создал документ одновременно с нами — это нормально.
        pass

    document = await tree_events_col().find_one({"_id": chat_id})

    return {
        "toys": int(document["toys"]),
        "completed": bool(document.get("completed")),
    }


async def rollback_participant(
    chat_id: int,
    user_id: int,
    before: Optional[dict],
) -> None:
    """Откатывает отметку игрока, если игрушку повесить не удалось."""
    if before is None:
        await tree_participants_col().delete_one(
            {"chat_id": chat_id, "user_id": user_id}
        )
        return

    await tree_participants_col().update_one(
        {"chat_id": chat_id, "user_id": user_id},
        {
            "$inc": {"toys_hung": -1},
            "$set": {"last_decorated_at": before.get("last_decorated_at")},
        },
    )


async def rollback_global_cooldown(
    user_id: int,
    before: Optional[dict],
) -> None:
    """Возвращает общий кулдаун игрока, если игрушку повесить не удалось."""
    previous = before.get("last_decorated_at") if before else None

    await tree_players_col().update_one(
        {"_id": user_id},
        {"$set": {"last_decorated_at": previous}},
    )


async def decorate_tree(chat_id: int, user_id: int) -> dict:
    """
    Пытается повесить игрушку. Кулдаун ОБЩИЙ для игрока во всех чатах:
    повесил игрушку в одном чате — в других тоже нужно ждать.
    Использует атомарные операции MongoDB, чтобы одновременные нажатия
    (в том числе в разных чатах) не обходили кулдаун.

    Возвращает {"status": ..., ...}:
      - "finished"  — ивент уже завершён;
      - "cooldown"  — кулдаун не прошёл (seconds_left);
      - "ok"        — игрушка повешена (toys);
      - "completed" — повешена последняя игрушка (toys).
    """
    tree = await get_tree(chat_id)

    if tree_is_finished(tree):
        return {"status": "finished", "toys": tree["toys"]}

    current_time = time.time()
    cooldown_edge = current_time - TREE_TOY_COOLDOWN_SECONDS

    # Шаг 1: атомарно «занимаем» общий кулдаун игрока. Если он ещё идёт,
    # фильтр не совпадёт, upsert попытается создать дубль _id и упадёт
    # с DuplicateKeyError — по нему и определяем кулдаун.
    try:
        before_cooldown = await tree_players_col().find_one_and_update(
            {
                "_id": user_id,
                "$or": [
                    {"last_decorated_at": None},
                    {"last_decorated_at": {"$lte": cooldown_edge}},
                ],
            },
            {"$set": {"last_decorated_at": current_time}},
            upsert=True,
            return_document=ReturnDocument.BEFORE,
        )
    except DuplicateKeyError:
        document = await tree_players_col().find_one({"_id": user_id})
        last = document.get("last_decorated_at") if document else None
        seconds_left = 0
        if last is not None:
            seconds_left = TREE_TOY_COOLDOWN_SECONDS - (
                current_time - float(last)
            )
        return {
            "status": "cooldown",
            "seconds_left": max(0, seconds_left),
            "toys": tree["toys"],
        }

    # Шаг 2: отмечаем участие игрока в этом чате (нужно для награды).
    before_member = await tree_participants_col().find_one_and_update(
        {"chat_id": chat_id, "user_id": user_id},
        {
            "$inc": {"toys_hung": 1},
            "$set": {"last_decorated_at": current_time},
        },
        upsert=True,
        return_document=ReturnDocument.BEFORE,
    )

    # Шаг 3: атомарно прибавляем игрушку на ёлку, не выходя за лимит.
    updated = await tree_events_col().find_one_and_update(
        {"_id": chat_id, "completed": False, "toys": {"$lt": TREE_GOAL}},
        {"$inc": {"toys": 1}},
        return_document=ReturnDocument.AFTER,
    )

    if updated is None:
        # Ёлку успели закончить, пока мы занимали кулдаун: откатываем всё.
        await rollback_participant(chat_id, user_id, before_member)
        await rollback_global_cooldown(user_id, before_cooldown)
        tree = await get_tree(chat_id)
        return {"status": "finished", "toys": tree["toys"]}

    toys = int(updated["toys"])

    if toys >= TREE_GOAL:
        await tree_events_col().update_one(
            {"_id": chat_id},
            {"$set": {"completed": True}},
        )
        return {"status": "completed", "toys": toys}

    return {"status": "ok", "toys": toys}


async def claim_tree_reward(
    chat_id: int,
    user_id: int,
    username: Optional[str],
) -> dict:
    """
    Выдаёт награду за ёлку. Награда одноразовая для игрока ВО ВСЕХ
    чатах: получил в одном — в других не получит.

    Возвращает {"status": ...}:
      - "not_finished"    — ёлка ещё не украшена;
      - "not_participant" — игрок не вешал игрушек в этом чате;
      - "already"         — награда уже получена (в этом или другом чате);
      - "error"           — начислить не удалось, награда не потрачена;
      - "ok"              — награда выдана.
    """
    tree = await tree_events_col().find_one({"_id": chat_id})

    if tree is None or not tree_is_finished(tree):
        return {"status": "not_finished"}

    member = await tree_participants_col().find_one(
        {"chat_id": chat_id, "user_id": user_id}
    )
    if member is None or int(member.get("toys_hung", 0)) < 1:
        return {"status": "not_participant"}

    # Атомарно «занимаем» награду игрока. Если она уже получена, фильтр
    # не совпадёт, upsert упрётся в дубль _id — это и есть «уже получил».
    try:
        await tree_players_col().find_one_and_update(
            {"_id": user_id, "reward_claimed": {"$ne": True}},
            {
                "$set": {
                    "reward_claimed": True,
                    "reward_chat_id": chat_id,
                    "reward_claimed_at": time.time(),
                }
            },
            upsert=True,
        )
    except DuplicateKeyError:
        return {"status": "already"}

    # Начисляем камни. Если не удалось — снимаем отметку, чтобы награда
    # не сгорела и игрок мог нажать кнопку ещё раз.
    try:
        await get_player(user_id, username)
        await players_col().update_one(
            {"_id": user_id},
            {"$inc": {"miracle_stones": TREE_REWARD_STONES}},
        )
    except Exception:
        logger.exception("Не удалось начислить награду за ёлку.")
        await tree_players_col().update_one(
            {"_id": user_id},
            {"$set": {"reward_claimed": False}},
        )
        return {"status": "error"}

    return {"status": "ok"}


async def decorate_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None:
        return

    if message.chat.type not in {"group", "supergroup"}:
        await snow_reply(update, 
            "🎄 Новогоднюю ёлку украшают всем чатом!\n"
            "🎲 Используй команду /decorate в групповом чате"
        )
        return

    tree = await get_tree(message.chat_id)

    # Ёлка уже украшена — показываем сообщение с наградой.
    if tree_is_finished(tree):
        await snow_reply(update, 
            tree_reward_text(),
            reply_markup=tree_reward_keyboard(),
        )
        return

    await snow_reply(update, 
        tree_text(tree["toys"]),
        reply_markup=tree_keyboard(),
    )


async def tree_decorate_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    message = query.message

    if message is None:
        await query.answer(
            "⚠️ Не удалось найти сообщение с ёлкой. "
            "Используй /decorate заново.",
            show_alert=True,
        )
        return

    chat_id = message.chat_id
    user_id = query.from_user.id

    result = await decorate_tree(chat_id, user_id)
    status = result["status"]

    if status == "finished":
        await query.answer(
            "🎄 Ивент завершён!\n"
            "✨ Ёлка уже полностью украшена, спасибо всем участникам!",
            show_alert=True,
        )
        return

    if status == "cooldown":
        await query.answer(
            f"🎄 Игрушка доступна раз в {tree_cooldown_phrase()}!\n"
            f"⏳ Подожди: {format_timer(result['seconds_left'])}",
            show_alert=True,
        )
        return

    # Игрушка повешена (обычная или последняя).
    await query.answer("🎄 Игрушка повешена!")

    try:
        await query.edit_message_text(
            tree_text(result["toys"]),
            reply_markup=tree_keyboard(),
        )
    except Exception:
        logger.info("Не удалось обновить сообщение с ёлкой.")

    if status == "completed":
        await context.bot.send_message(
            chat_id=chat_id,
            text=tree_reward_text(),
            reply_markup=tree_reward_keyboard(),
        )


async def tree_reward_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    message = query.message

    if message is None:
        await query.answer(
            "⚠️ Не удалось найти сообщение с наградой.",
            show_alert=True,
        )
        return

    result = await claim_tree_reward(
        message.chat_id,
        query.from_user.id,
        query.from_user.username,
    )
    status = result["status"]

    if status == "not_finished":
        await query.answer(
            "🎄 Ёлка ещё не украшена до конца!",
            show_alert=True,
        )
        return

    if status == "not_participant":
        await query.answer(
            "🎄 Ты не участвовал в ивенте!\n"
            "🤌🏻 Награду получают только те, "
            "кто повесил хотя бы одну игрушку.",
            show_alert=True,
        )
        return

    if status == "already":
        await query.answer(
            "🎁 Ты уже получил свою награду!\n"
            "❄️ Награда за ёлку выдаётся один раз.",
            show_alert=True,
        )
        return

    if status == "error":
        await query.answer(
            "⚠️ Не удалось выдать награду. Нажми кнопку ещё раз.",
            show_alert=True,
        )
        return

    await query.answer(
        "🎁 Награда получена!\n"
        f"💎 Тебе начислено камней чудес: {TREE_REWARD_STONES}",
        show_alert=True,
    )


# =========================================================
# ❄️ ЗИМНИЙ ИВЕНТ: СНЕЖИНКИ И ЯЩИКИ
# =========================================================

async def has_goat_stone(user_id: int) -> bool:
    document = await event_players_col().find_one({"_id": int(user_id)})
    return bool(document and document.get("goat_unlocked"))


async def collect_snowflake(user_id: int, payload: str) -> dict:
    """
    Собирает снежинку по ссылке из сообщения. Токен одноразовый, привязан
    к игроку и дню — по старым сообщениям собрать ничего нельзя.
    Статусы: "melted" (устарела/чужая/неверная), "already", "ok" (+ count).
    """
    token = payload[len("snow_"):] if payload.startswith("snow_") else ""
    if not token or len(token) > 40:
        return {"status": "melted"}

    day = snow_day()

    # Атомарно «гасим» токен: сработает только один раз и только для владельца.
    taken = await snow_tokens_col().find_one_and_update(
        {"_id": token, "user_id": user_id, "day": day, "used": False},
        {"$set": {"used": True}},
    )

    if taken is None:
        document = await snow_tokens_col().find_one({"_id": token})
        if document and document.get("user_id") == user_id \
                and document.get("day") == day and document.get("used"):
            current = await event_players_col().find_one({"_id": user_id})
            count = int(current.get("snow_collected", 0)) if current else 0
            return {"status": "already", "count": count}
        return {"status": "melted"}

    updated = await event_players_col().find_one_and_update(
        {"_id": user_id},
        {"$inc": {"snowflakes": 1, "snow_collected": 1}},
        return_document=ReturnDocument.AFTER,
    )

    return {"status": "ok", "count": int(updated.get("snow_collected", 1))}


async def collect_snowflake_command(update: Update, payload: str) -> None:
    result = await collect_snowflake(update.effective_user.id, payload)

    if result["status"] == "melted":
        await update.message.reply_text(
            "❄️ Эта снежинка уже растаяла!\n"
            "🎲 Ищи новые — они появляются в сообщениях бота"
        )
        return

    total = f"📦 Всего за день: {result['count']} из {SNOW_PER_DAY}"

    if result["status"] == "already":
        await update.message.reply_text(
            "❄️ Эту снежинку ты уже собрал сегодня!\n" + total
        )
        return

    await update.message.reply_text("❄️ Собрана 1 снежинка!\n" + total)


def roll_crate_reward(opened: int, has_goat: bool) -> tuple[str, int]:
    """Что выпало из ящика. На 12-м ящике Козочка гарантирована."""
    if not has_goat and opened >= CRATE_PITY:
        return "goat", 0

    options = [
        (kind, weight)
        for kind, weight in CRATE_WEIGHTS
        if kind != "goat" or not has_goat
    ]
    kind = random.choices(
        [kind for kind, _ in options],
        weights=[weight for _, weight in options],
    )[0]

    if kind == "snow":
        return kind, random.randint(*CRATE_SNOW_RANGE)
    if kind == "stones":
        return kind, random.randint(*CRATE_STONES_RANGE)
    return kind, 0


async def open_crate(user_id: int, username: Optional[str]) -> dict:
    """
    Открывает ящик за 12 снежинок. Статусы: "no_snow" (have), "error",
    "ok" (reward, amount, opened, has_goat).
    """
    col = event_players_col()

    # Атомарно списываем снежинки — быстрые нажатия не сделают минус.
    document = await col.find_one_and_update(
        {"_id": user_id, "snowflakes": {"$gte": CRATE_COST}},
        {"$inc": {"snowflakes": -CRATE_COST, "crates_opened": 1}},
        return_document=ReturnDocument.AFTER,
    )

    if document is None:
        current = await col.find_one({"_id": user_id})
        have = int(current.get("snowflakes", 0)) if current else 0
        return {"status": "no_snow", "have": have}

    opened = int(document.get("crates_opened", 1))
    had_goat = bool(document.get("goat_unlocked"))
    reward, amount = roll_crate_reward(opened, had_goat)

    try:
        if reward == "snow":
            await col.update_one(
                {"_id": user_id}, {"$inc": {"snowflakes": amount}}
            )
        elif reward == "stones":
            await get_player(user_id, username)
            await players_col().update_one(
                {"_id": user_id}, {"$inc": {"miracle_stones": amount}}
            )
        elif reward == "goat":
            await col.update_one(
                {"_id": user_id}, {"$set": {"goat_unlocked": True}}
            )
    except Exception:
        logger.exception("Не удалось выдать награду из ящика.")
        await col.update_one(
            {"_id": user_id},
            {"$inc": {"snowflakes": CRATE_COST, "crates_opened": -1}},
        )
        return {"status": "error"}

    return {
        "status": "ok",
        "reward": reward,
        "amount": amount,
        "opened": opened,
        "has_goat": had_goat or reward == "goat",
    }


def crate_result_text(result: dict) -> str:
    reward = result["reward"]
    amount = result["amount"]

    if reward == "empty":
        return "📦 Ты открыл ящик!\n🕳 Там ничего не оказалось."

    if reward == "stones":
        word = _plural_ru(amount, "камень", "камня", "камней")
        verb = "был" if amount % 10 == 1 and amount != 11 else "было"
        return (
            "📦 Ты открыл ящик!\n"
            f"💎 Там {verb} {amount} {word} чудес."
        )

    if reward == "snow":
        word = _plural_ru(amount, "снежинка", "снежинки", "снежинок")
        verb = "была" if amount % 10 == 1 and amount != 11 else "было"
        return (
            "📦 Ты открыл ящик!\n"
            f"❄️ Там {verb} {amount} {word}."
        )

    return "📦 Ты открыл ящик!\n🐐 Там был камень чудес Козы."


def event_text(opened: int, has_goat: bool) -> str:
    if has_goat:
        counter = f"📦 Открыто: {opened}"
    else:
        counter = f"📦 Открыто: {opened} из {CRATE_PITY}"

    return f"🐐 Скоро в магазине!\n{counter}"


def event_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "❄️ Открыть ящик",
                callback_data=f"event_open:{int(user_id)}",
            )
        ]]
    )


async def event_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None or update.effective_user is None:
        return

    user_id = update.effective_user.id
    document = await event_players_col().find_one({"_id": user_id})
    opened = int(document.get("crates_opened", 0)) if document else 0
    has_goat = bool(document and document.get("goat_unlocked"))

    await snow_reply(update, 
        event_text(opened, has_goat),
        reply_markup=event_keyboard(user_id),
    )


async def event_open_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    _, _, owner_text = query.data.partition(":")

    try:
        owner_id = int(owner_text)
    except ValueError:
        await query.answer("⚠️ Кнопка недействительна.", show_alert=True)
        return

    if query.from_user.id != owner_id:
        await query.answer(
            "Эта кнопка предназначена другому игроку.\n"
            "Используй команду /event, чтобы открыть свою.",
            show_alert=True,
        )
        return

    result = await open_crate(owner_id, query.from_user.username)

    if result["status"] == "no_snow":
        await query.answer(
            f"📦 Для покупки нужно {CRATE_COST} снежинок!\n"
            f"❄️ У тебя: {result['have']}",
            show_alert=True,
        )
        return

    if result["status"] == "error":
        await query.answer(
            "⚠️ Не удалось открыть ящик. Снежинки не потрачены, "
            "попробуй ещё раз.",
            show_alert=True,
        )
        return

    await query.answer(crate_result_text(result), show_alert=True)

    try:
        await query.edit_message_text(
            event_text(result["opened"], result["has_goat"]),
            reply_markup=event_keyboard(owner_id),
        )
    except Exception:
        logger.info("Не удалось обновить сообщение /event.")


# =========================================================
# 🛠 АДМИН-ПАНЕЛЬ
# Работает только для ADMIN_ID и только в личке с ботом.
# Остальным бот не отвечает вообще.
# =========================================================

# Когда чат последний раз записывали в базу (чтобы не писать на каждое
# сообщение).
chat_seen_cache: dict[int, float] = {}


def is_admin(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat

    return (
        ADMIN_ID != 0
        and user is not None
        and user.id == ADMIN_ID
        and chat is not None
        and chat.type == "private"
    )


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "📣 Написать в группу",
                callback_data="adm_chats",
            )
        ]]
    )


def build_admin_help() -> str:
    talismans = ", ".join(
        f"{data['emoji']} {data['name']}"
        for data in TALISMANS.values()
    )

    return (
        "🛠 Админ-панель\n\n"
        "💎 /give <id или @ник> <число>\n"
        "Выдать камни чудес (с минусом — забрать).\n"
        "Пример: /give 123456789 25\n\n"
        "🔄 /talisman <id или @ник> <талисман>\n"
        "Сменить талисман игроку. Если указать только талисман — "
        "он сменится у тебя.\n"
        "Пример: /talisman @nick Черепаха\n\n"
        "📣 /chats\n"
        "Выбрать группу и написать в неё от имени бота.\n\n"
        f"Талисманы: {talismans}"
    )


def player_label(player: dict) -> str:
    username = player.get("username")
    if username:
        return f"@{username} ({player['user_id']})"
    return str(player["user_id"])


async def resolve_player_id(token: str) -> Optional[int]:
    """Ищет игрока по числовому ID или по @username."""
    token = token.strip()

    if token.startswith("@"):
        name = token[1:]
        if not name:
            return None

        document = await players_col().find_one(
            {
                "username": {
                    "$regex": f"^{re.escape(name)}$",
                    "$options": "i",
                }
            },
            {"_id": 1},
        )
        return int(document["_id"]) if document else None

    if token.isdigit():
        user_id = int(token)
        document = await players_col().find_one(
            {"_id": user_id},
            {"_id": 1},
        )
        return user_id if document else None

    return None


def match_talisman(token: str) -> tuple[Optional[str], list[str]]:
    """
    Находит талисман по названию (рус./англ., можно часть слова).
    Возвращает (ключ, []) или (None, [возможные ключи]).
    """
    prepared = (
        token.strip().lower()
        .replace("ё", "е")
        .replace("-", " ")
        .replace("_", " ")
    )

    if not prepared:
        return None, []

    exact = []
    partial = []

    for key, data in TALISMANS.items():
        names = {
            key.replace("_", " "),
            data["name"].lower().replace("ё", "е"),
        }

        if prepared in names:
            exact.append(key)
            continue

        if len(prepared) >= 3 and any(
            word.startswith(prepared)
            for name in names
            for word in name.split()
        ):
            partial.append(key)

    if len(exact) == 1:
        return exact[0], []

    matches = exact or partial
    if len(matches) == 1:
        return matches[0], []

    return None, matches


# ---------------------------------------------------------
# Какие группы знает бот
# ---------------------------------------------------------

async def remember_chat(chat) -> None:
    if chat is None or chat.type not in {"group", "supergroup"}:
        return

    await chats_col().update_one(
        {"_id": chat.id},
        {
            "$set": {
                "title": chat.title or str(chat.id),
                "type": chat.type,
                "active": True,
                "last_seen_at": time.time(),
            }
        },
        upsert=True,
    )


async def record_group_chat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    chat = update.effective_chat
    if chat is None:
        return

    if time.time() - chat_seen_cache.get(chat.id, 0) < 600:
        return

    chat_seen_cache[chat.id] = time.time()

    try:
        await remember_chat(chat)
    except Exception:
        logger.exception("Не удалось записать группу в базу.")


async def bot_chat_member_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Бота добавили в группу или убрали из неё."""
    event = update.my_chat_member
    if event is None:
        return

    chat = event.chat
    if chat.type not in {"group", "supergroup"}:
        return

    member = event.new_chat_member
    is_in_chat = member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )

    try:
        await chats_col().update_one(
            {"_id": chat.id},
            {
                "$set": {
                    "title": chat.title or str(chat.id),
                    "type": chat.type,
                    "active": is_in_chat,
                    "last_seen_at": time.time(),
                }
            },
            upsert=True,
        )
    except Exception:
        logger.exception("Не удалось обновить статус группы.")

    chat_seen_cache.pop(chat.id, None)


async def load_admin_chats(bot) -> list[dict]:
    known_docs = await chats_col().find({}, {"_id": 1}).to_list(length=None)
    known_ids = {int(doc["_id"]) for doc in known_docs}

    # Группы, которые бот видел до появления админ-панели.
    legacy_ids = set(await chat_members_col().distinct("chat_id"))
    legacy_ids.update(await tree_events_col().distinct("_id"))

    for chat_id in legacy_ids - known_ids:
        try:
            chat = await bot.get_chat(int(chat_id))
        except Exception:
            # Бота там уже нет — запоминаем, чтобы не спрашивать снова.
            await chats_col().update_one(
                {"_id": int(chat_id)},
                {"$set": {"title": None, "active": False, "last_seen_at": 0}},
                upsert=True,
            )
            continue

        await remember_chat(chat)

    return await (
        chats_col()
        .find({"active": True})
        .sort("last_seen_at", -1)
        .to_list(length=50)
    )


async def show_admin_chats(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    chats = await load_admin_chats(context.bot)

    rows = []
    for chat in chats:
        title = chat.get("title") or str(chat["_id"])
        if len(title) > 40:
            title = title[:39] + "…"

        rows.append([
            InlineKeyboardButton(
                title,
                callback_data=f"adm_chat:{chat['_id']}",
            )
        ])

    rows.append([
        InlineKeyboardButton("❌ Отмена", callback_data="adm_cancel")
    ])

    if chats:
        text = "📣 Выбери группу, в которую написать от имени бота:"
    else:
        text = (
            "Бот пока не видит ни одной группы.\n"
            "Группа появится в списке, как только в ней кто-нибудь "
            "напишет или бота добавят заново."
        )

    markup = InlineKeyboardMarkup(rows)

    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text,
                reply_markup=markup,
            )
        except Exception:
            await update.callback_query.message.reply_text(
                text,
                reply_markup=markup,
            )
    elif update.message:
        await update.message.reply_text(text, reply_markup=markup)


# ---------------------------------------------------------
# Команды
# ---------------------------------------------------------

async def admin_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if not is_admin(update):
        return

    await update.message.reply_text(
        build_admin_help(),
        reply_markup=admin_menu_keyboard(),
    )


async def admin_chats_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if not is_admin(update):
        return

    await show_admin_chats(update, context)


async def admin_give(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if not is_admin(update):
        return

    args = context.args or []

    if len(args) != 2:
        await update.message.reply_text(
            "Использование: /give <id или @ник> <число>\n"
            "Пример: /give 123456789 25\n"
            "С минусом камни забираются: /give @nick -10"
        )
        return

    user_id = await resolve_player_id(args[0])
    if user_id is None:
        await update.message.reply_text(
            "⚠️ Игрок не найден. Он должен хотя бы раз попасть в игру "
            "(написать боту или в чате с ботом)."
        )
        return

    try:
        amount = int(args[1])
    except ValueError:
        await update.message.reply_text("⚠️ Количество должно быть числом.")
        return

    if abs(amount) > 1_000_000:
        await update.message.reply_text(
            "⚠️ Слишком большое число (максимум 1 000 000)."
        )
        return

    player = await get_player(user_id)
    before = int(player.get("miracle_stones", 0))
    after = max(0, before + amount)

    player["miracle_stones"] = after
    await save_player(player)

    await update.message.reply_text(
        f"💎 Камни чудес игрока {player_label(player)}: "
        f"{before} → {after}"
    )


async def admin_talisman(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if not is_admin(update):
        return

    args = context.args or []

    if not args:
        talismans = ", ".join(
            f"{data['emoji']} {data['name']}"
            for data in TALISMANS.values()
        )
        await update.message.reply_text(
            "Использование:\n"
            "/talisman <id или @ник> <талисман> — игроку\n"
            "/talisman <талисман> — себе\n\n"
            f"Талисманы: {talismans}"
        )
        return

    if len(args) == 1:
        user_id = update.effective_user.id
        talisman_token = args[0]
    else:
        target_token = args[0]
        talisman_token = " ".join(args[1:])

        if target_token.lower() in {"me", "я", "мне"}:
            user_id = update.effective_user.id
        else:
            user_id = await resolve_player_id(target_token)
            if user_id is None:
                await update.message.reply_text(
                    "⚠️ Игрок не найден. Он должен хотя бы раз попасть "
                    "в игру (написать боту или в чате с ботом)."
                )
                return

    key, options = match_talisman(talisman_token)

    if key is None:
        if options:
            names = ", ".join(
                f"{TALISMANS[option]['emoji']} {TALISMANS[option]['name']}"
                for option in options
            )
            await update.message.reply_text(
                f"⚠️ Под «{talisman_token}» подходит несколько: {names}.\n"
                "Напиши название полностью."
            )
        else:
            await update.message.reply_text(
                f"⚠️ Не знаю талисман «{talisman_token}». "
                "Список — в /admin."
            )
        return

    # Если игрок участвует в обмене Лисицы — завершаем обмен досрочно,
    # иначе по его окончании талисман вернулся бы к старому.
    swap_cancelled = False
    active_swap = await find_active_swap(user_id)
    if active_swap:
        await restore_swap(active_swap["_id"])
        swap_cancelled = True

    player = await get_player(user_id, update.effective_user.username
                              if user_id == update.effective_user.id
                              else None)

    old_key = normalize_talisman(player.get("talisman"))
    player["talisman"] = key
    player["fox_pending_first_id"] = None
    clear_bee_pending_source(player)
    await save_player(player)

    text = (
        f"{TALISMANS[old_key]['emoji']} → {TALISMANS[key]['emoji']}\n"
        f"Талисман игрока {player_label(player)} теперь: "
        f"{TALISMANS[key]['name']}"
    )

    if swap_cancelled:
        text += "\n(Обмен Лисицы с его участием завершён досрочно.)"

    await update.message.reply_text(text)


# ---------------------------------------------------------
# Кнопки и сообщения от имени бота
# ---------------------------------------------------------

async def admin_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query

    if not is_admin(update):
        await query.answer()
        return

    data = query.data

    if data == "adm_chats":
        await query.answer()
        await show_admin_chats(update, context)
        return

    if data == "adm_cancel":
        context.user_data.pop("admin_send_chat", None)
        context.user_data.pop("admin_send_title", None)
        await query.answer("Отменено")
        try:
            await query.edit_message_text(
                build_admin_help(),
                reply_markup=admin_menu_keyboard(),
            )
        except Exception:
            pass
        return

    if data.startswith("adm_chat:"):
        try:
            chat_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.answer()
            return

        document = await chats_col().find_one({"_id": chat_id})
        title = (document or {}).get("title") or str(chat_id)

        context.user_data["admin_send_chat"] = chat_id
        context.user_data["admin_send_title"] = title

        await query.answer()
        try:
            await query.edit_message_text(
                f"✍️ Пиши сообщение для группы «{title}».\n"
                "Отправь его мне одним сообщением — бот отправит его "
                "в группу от своего имени (текст, фото, стикер — "
                "что угодно).",
                reply_markup=InlineKeyboardMarkup(
                    [[
                        InlineKeyboardButton(
                            "❌ Отмена",
                            callback_data="adm_cancel",
                        )
                    ]]
                ),
            )
        except Exception:
            pass
        return

    await query.answer()


async def admin_message_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None or not is_admin(update):
        return

    chat_id = context.user_data.get("admin_send_chat")
    if chat_id is None:
        return

    title = context.user_data.get("admin_send_title") or str(chat_id)
    context.user_data.pop("admin_send_chat", None)
    context.user_data.pop("admin_send_title", None)

    try:
        await context.bot.copy_message(
            chat_id=chat_id,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
        )
    except Exception as error:
        logger.warning("Не удалось отправить сообщение в группу: %s", error)
        await message.reply_text(
            f"⚠️ Не удалось отправить в «{title}»:\n{error}"
        )
        return

    await message.reply_text(
        f"✅ Отправлено в «{title}»",
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "📣 Написать ещё",
                    callback_data="adm_chats",
                )
            ]]
        ),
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

    if query.data.startswith("event_open:"):
        await event_open_callback(update, context)
        return

    if query.data == "tree_decorate":
        await tree_decorate_callback(update, context)
        return

    if query.data == "tree_reward":
        await tree_reward_callback(update, context)
        return

    if query.data.startswith("adm_"):
        await admin_callback(update, context)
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

async def on_startup(application: Application) -> None:
    global BOT_USERNAME
    BOT_USERNAME = application.bot.username
    await init_db()


async def on_shutdown(application: Application) -> None:
    await close_db()


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Не найден TELEGRAM_BOT_TOKEN")

    if not MONGO_URL:
        raise RuntimeError("Не найден MONGO_URL")

    if not ADMIN_ID:
        logger.warning("ADMIN_ID не задан — админ-панель отключена.")

    application = (
        Application
        .builder()
        .token(TOKEN)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )

    # Команды.
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("power", power))
    application.add_handler(CommandHandler("decorate", decorate_command))
    application.add_handler(CommandHandler("event", event_command))

    # 🛠 Админ-панель (работает только для ADMIN_ID).
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("give", admin_give))
    application.add_handler(CommandHandler("talisman", admin_talisman))
    application.add_handler(CommandHandler("chats", admin_chats_command))

    # Запоминаем группы, где сидит бот (для списка в админ-панели).
    application.add_handler(
        ChatMemberHandler(
            bot_chat_member_update,
            ChatMemberHandler.MY_CHAT_MEMBER,
        )
    )
    application.add_handler(
        MessageHandler(filters.ChatType.GROUPS, record_group_chat),
        group=-1,
    )

    # Сообщение админа в личке — отправляется в выбранную группу.
    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND,
            admin_message_handler,
        )
    )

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

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()