from dataclasses import dataclass
import os
from dotenv import load_dotenv

load_dotenv()


def _parse_optional_int(raw: str | None) -> int | None:
    cleaned = (raw or "").strip().strip('"').strip("'")
    return int(cleaned) if cleaned.isdigit() else None


def _parse_float(raw: str | None, default: float, min_val: float, max_val: float) -> float:
    cleaned = (raw or "").strip().strip('"').strip("'")
    if not cleaned:
        return default
    try:
        val = float(cleaned)
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


@dataclass(frozen=True)
class BotConfig:
    """Cấu hình tập trung cho toàn bộ bot LuLu."""

    discord_token: str | None
    database_url: str
    llm_api_key: str | None
    system_prompt: str
    commander_id: int | None
    emoji_guild_id: int | None
    auto_reply_chance: float = 0.05
    auto_reply_cooldown_seconds: float = 120.0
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
            auto_reply_chance=_parse_float(os.getenv("AUTO_REPLY_CHANCE"), 0.08, 0.0, 1.0),
            auto_reply_cooldown_seconds=_parse_float(os.getenv("AUTO_REPLY_COOLDOWN"), 120.0, 0.0, 3600.0),
        )
