import asyncio
from collections import OrderedDict, deque
import ipaddress
import re
import urllib.parse
import aiohttp
import discord

from data import db
from gemini.serv import condense_memories, embed_text, summarize_conversation

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_IMAGES_PER_REQUEST = 1
SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"}
SUPPORTED_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
URL_RE = re.compile(r'https?://[^\s<>()]+', re.IGNORECASE)


def _infer_mime_from_name(name: str) -> str | None:
    lower = (name or "").split("?", 1)[0].split("#", 1)[0].lower()
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".gif"):
        return "image/gif"
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    return None


def _is_safe_public_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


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

    def __init__(self, bot: discord.Client, emoji_guild_id: int | None = None, max_cached_channels: int = 200):
        self.bot = bot
        self.emoji_guild_id = emoji_guild_id
        self._max_cached_channels = max_cached_channels
        self._channel_cache: OrderedDict[int, deque[dict]] = OrderedDict()
        self._last_fetch_too_large = False
        self._condensing_users: set[str] = set()
        self._summarizing_sessions: set[str] = set()

    @staticmethod
    def get_session_id(message: discord.Message) -> str:
        if message.guild:
            return f"channel_{message.channel.id}"
        return f"dm_{message.author.id}"

    @staticmethod
    def format_identity(
        author: discord.User | discord.Member,
        is_commander: bool | None = None,
        include_id: bool = True,
    ) -> str:
        display_name = getattr(author, "display_name", None) or getattr(author, "name", None) or "Thành viên"
        username = getattr(author, "name", None)
        uid = getattr(author, "id", None)
        meta_parts = []
        if isinstance(username, str) and username:
            meta_parts.append(f"@{username}")
        if include_id and isinstance(uid, int) and not isinstance(uid, bool):
            meta_parts.append(f"ID: {uid}")
        base = f"{display_name} ({' | '.join(meta_parts)})" if meta_parts else display_name
        if is_commander is True:
            return f"Chỉ huy - {base}"
        if is_commander is False:
            return f"Thành viên - {base}"
        return base

    @staticmethod
    def format_user_prompt(author: discord.User | discord.Member, is_commander: bool, prompt: str) -> str:
        speaker_label = MemoryService.format_identity(author, is_commander=is_commander, include_id=False)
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

    def _format_channel_entry(self, msg: discord.Message) -> dict | None:
        author = getattr(msg, "author", None)
        if not author or getattr(author, "bot", False) or author == self.bot.user:
            return None
        content = (getattr(msg, "clean_content", None) or getattr(msg, "content", "") or "").strip()
        stickers = self.extract_sticker_labels(msg)
        if stickers:
            sticker_tag = f"[Sticker: {', '.join(stickers)}]"
            content = f"{content} {sticker_tag}".strip()
        if not content or content.startswith(("!", "/", ".")):
            return None
        cmd_id = getattr(getattr(self.bot, "config", None), "commander_id", None)
        uid = getattr(author, "id", None)
        is_cmd = (isinstance(cmd_id, int) and uid == cmd_id) if isinstance(uid, int) else None
        return {
            "id": getattr(msg, "id", None),
            "author": self.format_identity(author, is_commander=is_cmd, include_id=False),
            "content": content,
        }

    def _get_or_create_channel_deque(self, channel_id: int, limit: int = 50) -> deque[dict]:
        dq = self._channel_cache.get(channel_id)
        if dq is None:
            dq = deque(maxlen=limit)
            self._channel_cache[channel_id] = dq
        else:
            self._channel_cache.move_to_end(channel_id)
        while len(self._channel_cache) > self._max_cached_channels:
            self._channel_cache.popitem(last=False)
        return dq

    def record_channel_message(self, message: discord.Message) -> None:
        if not message.guild:
            return
        channel_id = getattr(message.channel, "id", None)
        if not isinstance(channel_id, int) or channel_id not in self._channel_cache:
            return
        entry = self._format_channel_entry(message)
        if not entry:
            return
        dq = self._get_or_create_channel_deque(channel_id)
        if entry["id"] is not None and any(item.get("id") == entry["id"] for item in dq):
            return
        dq.append(entry)

    def update_channel_message(self, message: discord.Message) -> None:
        if not message.guild:
            return
        channel_id = getattr(message.channel, "id", None)
        msg_id = getattr(message, "id", None)
        if not isinstance(channel_id, int) or channel_id not in self._channel_cache or msg_id is None:
            return
        dq = self._channel_cache[channel_id]
        entry = self._format_channel_entry(message)
        for idx, item in enumerate(dq):
            if item.get("id") == msg_id:
                if entry:
                    dq[idx] = entry
                else:
                    del dq[idx]
                break

    def remove_channel_message(self, channel_id: int, message_id: int) -> None:
        dq = self._channel_cache.get(channel_id)
        if not dq:
            return
        for idx, item in enumerate(dq):
            if item.get("id") == message_id:
                del dq[idx]
                break

    async def get_channel_recent_context(
        self,
        message: discord.Message,
        limit: int = 25,
        exclude_texts: set[str] | None = None,
    ) -> str:
        if not message.guild or not hasattr(message.channel, "history"):
            return ""

        channel_id = getattr(message.channel, "id", None)
        msg_id = getattr(message, "id", None)

        if isinstance(channel_id, int) and channel_id in self._channel_cache:
            dq = self._get_or_create_channel_deque(channel_id, limit=max(limit, 50))
        else:
            seeded: list[dict] = []
            try:
                async for prev_msg in message.channel.history(limit=max(limit, 50), before=message):
                    entry = self._format_channel_entry(prev_msg)
                    if entry:
                        seeded.append(entry)
            except Exception:
                return ""
            seeded.reverse()
            if isinstance(channel_id, int):
                dq = self._get_or_create_channel_deque(channel_id, limit=max(limit, 50))
                dq.extend(seeded)
            else:
                dq = deque(seeded, maxlen=max(limit, 50))

        skip_set = exclude_texts or set()
        recent_lines = [
            f"[{item['author']}]: {item['content']}"
            for item in dq
            if item.get("id") != msg_id and item.get("content", "").strip().lower() not in skip_set
        ][-limit:]
        if not recent_lines:
            return ""

        return "BỐI CẢNH VỪA DIỄN RA TRONG PHÒNG CHAT TRƯỚC ĐÓ:\n" + "\n".join(recent_lines)

    @staticmethod
    def extract_memory_intent(prompt: str) -> str | None:
        clean = (prompt or "").strip()
        lower = clean.lower()
        if not clean or clean.endswith("?"):
            return None
        false_positives = (
            "có nhớ", "còn nhớ", "nhớ không", "nhớ chưa", "nhớ nổi",
            "nhớ hồi", "nhớ ngày xưa", "nhớ lúc", "nhớ quá", "nhớ thật",
            "nhớ em", "nhớ anh", "nhớ bạn", "nhớ cậu", "nhớ nhà",
        )
        if any(phrase in lower for phrase in false_positives):
            return None

        patterns = [
            r'(?:hãy\s+)?ghi\s+nhớ\s*(?:rằng|là|về)?\s*[:,-]?\s*(.+)',
            r'(?:hãy\s+)?nhớ\s+(?:rằng|là|giúp\s+(?:anh|em|mình|tớ)|hộ\s+(?:anh|em|mình|tớ)|giùm\s+(?:anh|em|mình|tớ)|cho\s+(?:anh|em|mình|tớ))\s*[:,-]?\s*(.+)',
            r'\bremember\s+that\s*[:,-]?\s*(.+)',
        ]
        for pat in patterns:
            m = re.search(pat, clean, re.IGNORECASE)
            if m:
                fact = m.group(1).strip()
                if len(fact) >= 4:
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
        if user_id in self._condensing_users or not current_notes.strip():
            return
        self._condensing_users.add(user_id)
        try:
            condensed = await asyncio.to_thread(condense_memories, current_notes)
            if condensed and condensed != current_notes:
                updated = await asyncio.to_thread(
                    db.update_auto_notes_if_unchanged,
                    user_id,
                    current_notes,
                    condensed,
                    display_name,
                )
                if updated:
                    print(f"[LuLu Memory] Đã cô đọng hồ sơ {display_name} thành công: {condensed}")
        except Exception as e:
            print(f"[LuLu Memory] Lỗi khi cô đọng hồ sơ cho {display_name}: {e}")
        finally:
            self._condensing_users.discard(user_id)

    async def roll_session_summary(self, session_id: str, pruned_rows: list[dict]) -> None:
        if not pruned_rows or session_id in self._summarizing_sessions:
            return
        self._summarizing_sessions.add(session_id)
        try:
            old_summary = await asyncio.to_thread(db.get_session_summary, session_id)
            new_summary = await asyncio.to_thread(summarize_conversation, old_summary, pruned_rows)
            if new_summary and new_summary != old_summary:
                await asyncio.to_thread(db.set_session_summary, session_id, new_summary)
                await self.store_episodic_memory(session_id, "", new_summary)
        except Exception as e:
            print(f"[LuLu Summary] Lỗi khi cập nhật tóm tắt kênh {session_id}: {e}")
        finally:
            self._summarizing_sessions.discard(session_id)

    async def store_episodic_memory(self, session_id: str, user_id: str, content: str) -> None:
        clean = (content or "").strip()
        if len(clean) < 8:
            return
        try:
            vec = await asyncio.to_thread(embed_text, clean, "RETRIEVAL_DOCUMENT")
            if vec:
                await asyncio.to_thread(db.add_episodic_memory, session_id, user_id, clean, vec)
        except Exception:
            pass

    async def retrieve_episodic_memories(
        self,
        session_id: str,
        user_id: str,
        query: str,
        limit: int = 3,
    ) -> list[str]:
        clean = (query or "").strip()
        if len(clean) < 6:
            return []
        try:
            q_vec = await asyncio.to_thread(embed_text, clean, "RETRIEVAL_QUERY")
            if not q_vec:
                return []
            return await asyncio.to_thread(db.search_episodic_memories, session_id, user_id, q_vec, limit)
        except Exception:
            return []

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
    def extract_sticker_labels(message: discord.Message | None) -> list[str]:
        if message is None:
            return []
        return [s.name for s in (getattr(message, "stickers", None) or []) if getattr(s, "name", None)]

    @staticmethod
    def format_sticker_tag(
        message: discord.Message | None,
        has_visual: bool,
        is_reply: bool = False,
    ) -> str:
        stickers = [s for s in (getattr(message, "stickers", None) or []) if getattr(s, "name", None)]
        if not stickers:
            return ""
        names = ", ".join(s.name for s in stickers)
        only_lottie = all(getattr(s, "format", None) == discord.StickerFormatType.lottie for s in stickers)
        if not has_visual or only_lottie:
            prefix = "Sticker được nhắc tới" if is_reply else "Đã gửi sticker động"
            return f"[{prefix}: {names} (không đọc được ảnh)]"
        prefix = "Sticker được nhắc tới" if is_reply else "Đã gửi sticker"
        return f"[{prefix}: {names}]"

    async def _fetch_image_from_url(self, url: str) -> tuple[bytes, str] | None:
        self._last_fetch_too_large = False
        if not _is_safe_public_url(url):
            return None

        shared_client = getattr(self.bot, "web_client", None)
        owns_client = shared_client is None or getattr(shared_client, "closed", False)
        session = aiohttp.ClientSession() if owns_client else shared_client
        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with session.get(url, timeout=timeout, allow_redirects=True) as resp:
                if resp.status != 200 or not _is_safe_public_url(str(resp.url)):
                    return None
                if resp.content_length and resp.content_length > MAX_IMAGE_BYTES:
                    self._last_fetch_too_large = True
                    return None

                raw_ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if raw_ctype == "image/jpg":
                    raw_ctype = "image/jpeg"
                mime = raw_ctype if raw_ctype in SUPPORTED_IMAGE_TYPES else None
                if mime is None and raw_ctype in ("", "application/octet-stream", "binary/octet-stream"):
                    mime = _infer_mime_from_name(str(resp.url))
                if mime is None:
                    return None

                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > MAX_IMAGE_BYTES:
                        self._last_fetch_too_large = True
                        return None
                if buf:
                    return bytes(buf), mime
        except Exception:
            return None
        finally:
            if owns_client:
                await session.close()
        return None

    async def _extract_visual_with_meta(self, msg: discord.Message | None) -> tuple[tuple[bytes, str] | None, int, int]:
        if msg is None:
            return None, 0, 0

        chosen: tuple[bytes, str] | None = None
        oversize_count = 0
        extra_count = 0

        for att in getattr(msg, "attachments", []) or []:
            ctype = (getattr(att, "content_type", "") or "").split(";", 1)[0].strip().lower()
            fname = (getattr(att, "filename", "") or "").lower()
            size = getattr(att, "size", 0) or 0
            if ctype not in SUPPORTED_IMAGE_TYPES and not fname.endswith(SUPPORTED_IMAGE_EXTS):
                continue
            if size > MAX_IMAGE_BYTES:
                oversize_count += 1
                continue
            if chosen is not None:
                extra_count += 1
                continue
            if ctype == "image/jpg":
                ctype = "image/jpeg"
            elif ctype not in SUPPORTED_IMAGE_TYPES:
                ctype = _infer_mime_from_name(fname) or "image/jpeg"
            try:
                data = await att.read()
                if data:
                    if len(data) > MAX_IMAGE_BYTES:
                        oversize_count += 1
                    else:
                        chosen = (data, ctype)
            except Exception:
                continue

        for sticker in getattr(msg, "stickers", []) or []:
            fmt = getattr(sticker, "format", None)
            if fmt == discord.StickerFormatType.lottie:
                continue
            if chosen is not None:
                extra_count += 1
                continue
            mime = "image/gif" if fmt == discord.StickerFormatType.gif else "image/png"
            try:
                data = await sticker.read()
                if data:
                    if len(data) > MAX_IMAGE_BYTES:
                        oversize_count += 1
                    else:
                        chosen = (data, mime)
            except Exception:
                sticker_url = getattr(sticker, "url", None)
                if sticker_url:
                    fetched = await self._fetch_image_from_url(sticker_url)
                    if fetched:
                        chosen = fetched
                    elif self._last_fetch_too_large:
                        oversize_count += 1

        embed_urls: list[str] = []
        for emb in getattr(msg, "embeds", []) or []:
            for attr in ("image", "thumbnail"):
                media = getattr(emb, attr, None)
                media_url = getattr(media, "url", None) if media else None
                if media_url and media_url not in embed_urls:
                    embed_urls.append(media_url)

        for emb_url in embed_urls:
            if chosen is not None:
                extra_count += 1
                continue
            fetched = await self._fetch_image_from_url(emb_url)
            if fetched:
                chosen = fetched
            elif self._last_fetch_too_large:
                oversize_count += 1

        content = getattr(msg, "content", "") or ""
        for raw_url in URL_RE.findall(content):
            clean_url = raw_url.strip("<>").rstrip(".,!?)")
            if not _infer_mime_from_name(clean_url):
                continue
            if chosen is not None:
                if clean_url not in embed_urls:
                    extra_count += 1
                continue
            fetched = await self._fetch_image_from_url(clean_url)
            if fetched:
                chosen = fetched
            elif self._last_fetch_too_large:
                oversize_count += 1

        return chosen, oversize_count, extra_count

    async def _extract_visual_from_message(self, msg: discord.Message | None) -> tuple[bytes, str] | None:
        visual, _, _ = await self._extract_visual_with_meta(msg)
        return visual

    async def extract_images_with_meta(
        self,
        message: discord.Message,
        replied_message: discord.Message | None = None,
    ) -> tuple[list[tuple[bytes, str]], dict[str, int]]:
        visual, oversize, extra = await self._extract_visual_with_meta(message)
        if visual is None and replied_message is not None:
            rep_visual, rep_oversize, rep_extra = await self._extract_visual_with_meta(replied_message)
            visual = rep_visual
            oversize += rep_oversize
            extra += rep_extra
        images = [visual] if visual is not None else []
        return images, {"oversize_count": oversize, "extra_count": extra}

    async def extract_images(
        self,
        message: discord.Message,
        replied_message: discord.Message | None = None,
    ) -> list[tuple[bytes, str]]:
        images, _ = await self.extract_images_with_meta(message, replied_message=replied_message)
        return images
