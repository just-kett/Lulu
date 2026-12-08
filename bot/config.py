from dataclasses import dataclass
import os
from dotenv import load_dotenv

load_dotenv()


def _parse_optional_int(raw: str | None) -> int | None:
    cleaned = (raw or "").strip().strip('"').strip("'")
    return int(cleaned) if cleaned.isdigit() else None


def _parse_bool(raw: str | None, default: bool = True) -> bool:
    cleaned = (raw or "").strip().strip('"').strip("'").lower()
    if not cleaned:
        return default
    if cleaned in {"0", "false", "no", "off"}:
        return False
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    return default


@dataclass(frozen=True)
class BotConfig:
    """Cấu hình tập trung cho toàn bộ bot LuLu."""

    discord_token: str | None
    database_url: str
    llm_api_key: str | None
    system_prompt: str
    commander_id: int | None
    emoji_guild_id: int | None
    enable_search_grounding: bool = True
    search_model: str = "gemini-2.5-flash"
    timezone_name: str = "Asia/Ho_Chi_Minh"
    default_status: str = "𝑻𝒉𝒊𝒔 𝒊𝒔 𝑳𝒖𝒄𝒊𝒂, 𝒕𝒉𝒆 𝑮𝒓𝒂𝒚 𝑹𝒂𝒗𝒆𝒏 𝑪𝒂𝒑𝒕𝒂𝒊𝒏."

    @classmethod
    def from_env(cls) -> "BotConfig":
        load_dotenv()
        return cls(
            discord_token=os.getenv("TOKEN"),
            database_url=os.environ["DATABASE_URL"],
            llm_api_key=os.getenv("LLM"),
            system_prompt=os.getenv("SYSTEM_PROMPT") or "",
            commander_id=_parse_optional_int(os.getenv("COMMANDER_ID")),
            emoji_guild_id=_parse_optional_int(os.getenv("EMOJI_GUILD_ID")),
            enable_search_grounding=_parse_bool(os.getenv("ENABLE_SEARCH_GROUNDING"), default=True),
            search_model=(os.getenv("SEARCH_MODEL") or "").strip() or "gemini-2.5-flash",
            timezone_name=(os.getenv("BOT_TIMEZONE") or "").strip() or "Asia/Ho_Chi_Minh",
        )
