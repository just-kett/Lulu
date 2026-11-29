import asyncio
import re
import discord

from data import db
from gemini.serv import condense_memories

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGES_PER_REQUEST = 1
SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}
SUPPORTED_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def split_discord_message(text: str, limit: int = 1950) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    if len(clean) <= limit:
        return [clean]

    chunks: list[str] = []
    remaining = clean
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < 1:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class MemoryService:
    """Quản lý trí nhớ 3 tầng, ngữ cảnh kênh chat, emote và trích xuất ảnh đính kèm."""

    def __init__(self, bot: discord.Client, emoji_guild_id: int | None = None):
        self.bot = bot
        self.emoji_guild_id = emoji_guild_id

    @staticmethod
    def get_session_id(message: discord.Message) -> str:
        if message.guild:
            return f"channel_{message.channel.id}"
        return f"dm_{message.author.id}"

    @staticmethod
    def format_user_prompt(author: discord.User | discord.Member, is_commander: bool, prompt: str) -> str:
        speaker_label = f"Chỉ huy - {author.display_name}" if is_commander else f"{author.display_name}"
        return f"[{speaker_label}]: {prompt}"

    def get_emoji_source_guild(self, current_guild: discord.Guild | None) -> discord.Guild | None:
        if self.emoji_guild_id:
            dedicated_guild = self.bot.get_guild(self.emoji_guild_id)
            if dedicated_guild:
                return dedicated_guild
            print(f"[LuLu Warning] Không tìm thấy server emote có ID {self.emoji_guild_id} trong cache của bot!")
        return current_guild

    def get_server_emojis_context(self, guild: discord.Guild | None):
        all_emojis = []
        if guild and guild.emojis:
            all_emojis = [e for e in guild.emojis if getattr(e, 'available', True)]
        elif hasattr(self.bot, 'emojis') and self.bot.emojis:
            all_emojis = [e for e in self.bot.emojis if getattr(e, 'available', True)]

        if not all_emojis:
            return None, {}, {}

        emoji_lookup = {e.name.lower(): e for e in all_emojis}
        emoji_mention_map = {e.name.lower(): str(e) for e in all_emojis}
        names_str = ", ".join(f":{e.name}:" for e in all_emojis)
        instruction = (
            f"Danh sách emote tùy chỉnh của server:\n{names_str}\n"
            f"- Thả reaction vào tin nhắn: Bạn có thể chọn 1 emote hợp nhất với cảm xúc của bạn để thả reaction vào tin nhắn người dùng bằng cách thêm tag `[REACT: tên_emote]` ở cuối câu trả lời (ví dụ: `[REACT: {all_emojis[0].name}]`). Nếu không có emote nào hợp thì không cần thêm tag này.\n"
            f"- Dùng emote khi trả lời: Bạn có thể chèn emote vào lời thoại bằng cách viết `:tên_emote:`."
        )
        return instruction, emoji_lookup, emoji_mention_map

    async def get_channel_recent_context(self, message: discord.Message, limit: int = 50) -> str:
        if not message.guild or not hasattr(message.channel, "history"):
            return ""

        recent_chats = []
        try:
            async for prev_msg in message.channel.history(limit=limit, before=message):
                if getattr(prev_msg.author, "bot", False) or prev_msg.author == self.bot.user:
                    continue
                content = prev_msg.clean_content.strip()
                if content and not content.startswith(("!", "/", ".")):
                    recent_chats.append(f"[{prev_msg.author.display_name}]: {content}")
        except Exception:
            return ""

        if not recent_chats:
            return ""

        recent_chats.reverse()
        return "BỐI CẢNH VỪA DIỄN RA TRONG PHÒNG CHAT TRƯỚC ĐÓ:\n" + "\n".join(recent_chats)

    @staticmethod
    def extract_memory_intent(prompt: str) -> str | None:
        patterns = [
            r'(?:hãy\s+)?nhớ\s+(?:rằng|là|về|cho\s+(?:anh|em|mình|tớ)|giúp\s+(?:anh|em|mình|tớ)|hộ\s+(?:anh|em|mình|tớ)|giùm\s+(?:anh|em|mình|tớ))?\s*[:,-]?\s*(.+)',
            r'ghi\s+nhớ\s*(?:rằng|là|về)?\s*[:,-]?\s*(.+)',
            r'remember\s+(?:that|about)?\s*[:,-]?\s*(.+)',
        ]
        for pat in patterns:
            m = re.search(pat, prompt, re.IGNORECASE)
            if m:
                fact = m.group(1).strip()
                if len(fact) >= 3:
                    return fact
        return None

    @staticmethod
    def extract_mention_fact(prompt: str, target: discord.Member | discord.User) -> str | None:
        clean = prompt.strip()
        if clean.endswith('?') or any(q in clean.lower() for q in ['không?', 'chưa?', 'sao thế?', 'đâu rồi?', 'thế nào?', 'ở đâu?']):
            return None

        names = [rf'<@!?{target.id}>', rf'@{re.escape(target.display_name)}', rf'@{re.escape(target.name)}']
        name_pat = f'(?:{"|".join(names)})'

        pat1 = rf'{name_pat}(?:[\s,vàwith+]+(?:<@!?\d+>|@[\w\d_]+))*\s+((?:là|thích|rất|hay|ghét|sợ|mê|chuyên|khoái|bị|đang|vừa|cũng)\s+.+)'
        m1 = re.search(pat1, clean, re.IGNORECASE)
        if m1:
            fact = m1.group(1).strip()
            if len(fact) >= 3:
                return fact

        pat2 = rf'{name_pat}[,:-]?\s*(?:bạn\s+này|người\s+này|ông\s+này|bà\s+này|anh\s+này|chị\s+này|thằng\s+này|nó)\s+(.+)'
        m2 = re.search(pat2, clean, re.IGNORECASE)
        if m2:
            fact = m2.group(1).strip()
            if len(fact) >= 3:
                return fact

        pat3 = rf'^[^<@]*{name_pat}\s*[:\-=]\s*([^?!\n]+)$'
        m3 = re.search(pat3, clean, re.IGNORECASE)
        if m3:
            candidate = m3.group(1).strip()
            if candidate.lower() not in ['ơi', 'à', 'ê', 'chào', 'hello', 'hi'] and len(candidate) >= 3:
                return candidate

        return None

    async def condense_user_memory(self, user_id: str, display_name: str, current_notes: str) -> None:
        try:
            condensed = await asyncio.to_thread(condense_memories, current_notes)
            if condensed and condensed != current_notes:
                await asyncio.to_thread(db.set_user_notes, user_id, display_name, condensed)
                print(f"[LuLu Memory] Đã cô đọng hồ sơ {display_name} thành công: {condensed}")
        except Exception as e:
            print(f"[LuLu Memory] Lỗi khi cô đọng hồ sơ cho {display_name}: {e}")

    @staticmethod
    def sanitize_history_for_llm(history: list[dict]) -> list[dict]:
        sanitized = []
        for item in history:
            text = item.get("content", "")
            text = re.sub(r'<a?:([a-zA-Z0-9_]+):[^>]*>', r':\1:', text)
            text = re.sub(r'\[REACT:\s*[^\]]+\]', '', text).strip()
            text = re.sub(r'\[MEMO:\s*[^\]]+\]', '', text).strip()
            sanitized.append({"role": item.get("role", "user"), "content": text})
        return sanitized

    @staticmethod
    def format_emojis_in_text(text: str, emoji_mention_map: dict[str, str]) -> str:
        if not emoji_mention_map:
            return text
        normalized = re.sub(r'<a?:([a-zA-Z0-9_]+):[^>]*>', r':\1:', text)
        return re.sub(
            r'(?<!<)(?<!<a):([a-zA-Z0-9_]+):(?!\d+>)',
            lambda m: emoji_mention_map.get(m.group(1).lower(), m.group(0)),
            normalized,
        )

    @staticmethod
    async def extract_images(
        message: discord.Message,
        replied_message: discord.Message | None = None,
    ) -> list[tuple[bytes, str]]:
        candidates = list(getattr(message, "attachments", []) or [])
        if not candidates and replied_message is not None:
            candidates = list(getattr(replied_message, "attachments", []) or [])

        images: list[tuple[bytes, str]] = []
        for att in candidates:
            if len(images) >= MAX_IMAGES_PER_REQUEST:
                break
            ctype = (getattr(att, "content_type", "") or "").split(";", 1)[0].strip().lower()
            fname = (getattr(att, "filename", "") or "").lower()
            size = getattr(att, "size", 0) or 0
            if size > MAX_IMAGE_BYTES:
                continue
            if ctype not in SUPPORTED_IMAGE_TYPES and not fname.endswith(SUPPORTED_IMAGE_EXTS):
                continue
            if ctype not in SUPPORTED_IMAGE_TYPES:
                if fname.endswith(".png"):
                    ctype = "image/png"
                elif fname.endswith(".webp"):
                    ctype = "image/webp"
                elif fname.endswith(".gif"):
                    ctype = "image/gif"
                else:
                    ctype = "image/jpeg"
            elif ctype == "image/jpg":
                ctype = "image/jpeg"

            try:
                data = await att.read()
                if data:
                    images.append((data, ctype))
            except Exception:
                continue
        return images
