import os
import psycopg
from dotenv import load_dotenv

from data.pool import DatabasePool, SchemaInitializer
from data.repositories import MemoryRepository, MessageRepository, ModerationRepository

load_dotenv()

DATABASE_URL = os.environ["DATABASE_URL"]
MAX_MESSAGES = 36
HISTORY_TTL_HOURS = 24
MAX_CONN_AGE_SECONDS = 240

pool = DatabasePool(DATABASE_URL, max_size=4, max_conn_age=MAX_CONN_AGE_SECONDS)
_POOL = pool._pool
_schema = SchemaInitializer(pool)
messages = MessageRepository(pool, max_messages=MAX_MESSAGES, ttl_hours=HISTORY_TTL_HOURS)
memories = MemoryRepository(pool)
moderation = ModerationRepository(pool)


def _db_conn():
    return pool.connection()


def _close_quietly(conn) -> None:
    pool.close_quietly(conn)


def init_db() -> None:
    _schema.ensure_schema()


def save_message(
    session_id: str,
    role: str,
    content: str,
    author_id: str | None = None,
    author_name: str | None = None,
    target_user_id: str | None = None,
) -> None:
    messages.save_single(session_id, role, content, author_id, author_name, target_user_id)


def save_message_pair(
    session_id: str,
    user_content: str,
    user_author_id: str,
    user_author_name: str,
    model_content: str,
    bot_id: str = "bot",
    bot_name: str = "LuLu",
) -> None:
    messages.save_pair(session_id, user_content, user_author_id, user_author_name, model_content, bot_id, bot_name)


def load_history(session_id: str, max_age_hours: int = HISTORY_TTL_HOURS) -> list[dict]:
    return messages.load_history(session_id, max_age_hours)


def clear_history(session_id: str, author_id: str | None = None) -> None:
    messages.clear_history(session_id, author_id)


def get_user_memory(user_id: str) -> dict | None:
    return memories.get_user_memory(user_id)


def upsert_user_memory(
    user_id: str,
    display_name: str,
    role_type: str = "member",
    notes: str = "",
) -> None:
    memories.upsert_user_memory(user_id, display_name, role_type, notes)


def set_user_notes(
    user_id: str,
    display_name: str,
    notes: str,
    role_type: str = "member",
) -> None:
    memories.set_user_notes(user_id, display_name, notes, role_type)


def append_user_note(
    user_id: str,
    new_note: str,
    display_name: str = "",
    role_type: str = "member",
) -> tuple[bool, str]:
    return memories.append_user_note(user_id, new_note, display_name, role_type)


def remove_user_note_at(user_id: str, index_1based: int) -> tuple[bool, str]:
    return memories.remove_user_note_at(user_id, index_1based)


def reset_user_memory(user_id: str) -> None:
    memories.reset_user_memory(user_id)


def clear_all_memory_and_history() -> tuple[int, int]:
    return memories.clear_all()


def get_persona_rule(target_name: str = "", user_id: str | None = None) -> str | None:
    return memories.get_persona_rule(target_name, user_id=user_id)


def set_persona_rule(
    target_name: str,
    rule_text: str,
    user_id: str | None = None,
    display_label: str = "",
) -> None:
    memories.set_persona_rule(target_name, rule_text, user_id=user_id, display_label=display_label)


def delete_persona_rule(target_name: str = "", user_id: str | None = None) -> bool:
    return memories.delete_persona_rule(target_name, user_id=user_id)


def list_persona_rules() -> list[dict]:
    return memories.list_persona_rules()


def add_banned_item(
    guild_id: str,
    item_type: str,
    item_value: str,
    display_label: str = "",
    created_by: str = "",
) -> bool:
    return moderation.add_banned_item(guild_id, item_type, item_value, display_label, created_by)


def remove_banned_item(guild_id: str, item_type: str, item_value: str) -> bool:
    return moderation.remove_banned_item(guild_id, item_type, item_value)


def list_banned_items(guild_id: str, item_type: str | None = None) -> list[dict]:
    return moderation.list_banned_items(guild_id, item_type)


def add_warning(guild_id: str, user_id: str, reason: str, issued_by: str = "auto") -> int:
    return moderation.add_warning(guild_id, user_id, reason, issued_by)


def get_active_warnings(guild_id: str, user_id: str) -> list[dict]:
    return moderation.get_active_warnings(guild_id, user_id)


def clear_active_warnings(guild_id: str, user_id: str) -> int:
    return moderation.clear_active_warnings(guild_id, user_id)


def get_guild_mod_settings(guild_id: str) -> dict:
    return moderation.get_settings(guild_id)


def get_guild_max_warnings(guild_id: str) -> int:
    return moderation.get_settings(guild_id)["max_warnings"]


def set_guild_max_warnings(guild_id: str, max_warnings: int) -> None:
    moderation.set_max_warnings(guild_id, max_warnings)


def get_guild_mute_minutes(guild_id: str) -> int:
    return moderation.get_settings(guild_id)["mute_minutes"]


def set_guild_mute_minutes(guild_id: str, mute_minutes: int) -> None:
    moderation.set_mute_minutes(guild_id, mute_minutes)


def set_guild_antispam(guild_id: str, spam_limit: int, spam_window: int) -> None:
    moderation.set_antispam(guild_id, spam_limit, spam_window)


def set_guild_block_invites(guild_id: str, enabled: bool) -> None:
    moderation.set_block_invites(guild_id, enabled)


def health_check() -> bool:
    return pool.health_check()
