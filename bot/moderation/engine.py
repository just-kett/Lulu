import asyncio
from collections import OrderedDict, deque
from datetime import timedelta
import re
import time
import discord
from discord.ext import commands

from data import db
from moderation.parsers import (
    CUSTOM_EMOTE_RE,
    INVITE_RE,
    URL_RE,
    ZERO_WIDTH_RE,
    GifParser,
    MessagePayloadExtractor,
    WordFilter,
)


class ModerationEngine:
    """Bộ máy kiểm duyệt thời gian thực: cache quy tắc, phát hiện vi phạm, chống spam và xử phạt."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.filter_cache: dict[int, dict] = {}
        self.spam_tracker: dict[tuple[int, int], deque[float]] = {}
        self.verdict_cache: OrderedDict[int, tuple[float, str | None]] = OrderedDict()
        self._last_spam_cleanup: float = 0.0

    def invalidate_cache(self, guild_id: int) -> None:
        self.filter_cache.pop(guild_id, None)

    async def get_guild_rules(self, guild_id: int) -> dict:
        cached = self.filter_cache.get(guild_id)
        if cached is not None:
            return cached

        gid_str = str(guild_id)
        items, mod_cfg = await asyncio.gather(
            asyncio.to_thread(db.list_banned_items, gid_str),
            asyncio.to_thread(db.get_guild_mod_settings, gid_str),
        )

        word_patterns: list[tuple[str, re.Pattern]] = []
        emote_ids: set[str] = set()
        emote_names: set[str] = set()
        unicode_emotes: list[tuple[str, str]] = []
        sticker_ids: set[str] = set()
        sticker_names: set[str] = set()
        gif_keys: set[str] = set()
        gif_names: set[str] = set()

        for item in items:
            itype = item["item_type"]
            ival = item["item_value"]
            label = item["display_label"] or ival

            if itype == "word" and ival:
                try:
                    word_patterns.append((label, WordFilter.compile_pattern(ival)))
                except re.error:
                    continue
            elif itype == "emote":
                if ival.startswith("id:"):
                    emote_ids.add(ival[3:])
                elif ival.startswith("name:"):
                    emote_names.add(ival[5:])
                elif ival.startswith("unicode:"):
                    unicode_emotes.append((ival[8:], label))
                else:
                    unicode_emotes.append((ival, label))
            elif itype == "sticker":
                if ival.startswith("id:"):
                    sticker_ids.add(ival[3:])
                elif ival.startswith("name:"):
                    sticker_names.add(ival[5:])
                else:
                    sticker_ids.add(ival)
            elif itype == "gif" and ival:
                if ival.startswith("name:"):
                    gif_names.add(ival[5:])
                else:
                    gif_keys.add(ival)

        rules = {
            "word_patterns": word_patterns,
            "emote_ids": emote_ids,
            "emote_names": emote_names,
            "unicode_emotes": unicode_emotes,
            "sticker_ids": sticker_ids,
            "sticker_names": sticker_names,
            "gif_keys": gif_keys,
            "gif_names": gif_names,
            "max_warnings": mod_cfg["max_warnings"],
            "mute_minutes": mod_cfg["mute_minutes"],
            "spam_limit": mod_cfg["spam_limit"],
            "spam_window": mod_cfg["spam_window"],
            "block_invites": mod_cfg["block_invites"],
            "mod_log_channel_id": mod_cfg.get("mod_log_channel_id", ""),
        }
        self.filter_cache[guild_id] = rules
        return rules

    async def find_violation(self, message: discord.Message) -> str | None:
        if not message.guild:
            return None

        rules = await self.get_guild_rules(message.guild.id)
        contents, stickers, attachments, embeds = MessagePayloadExtractor.extract(message)

        for sticker in stickers:
            if str(sticker.id) in rules["sticker_ids"] or sticker.name.lower() in rules["sticker_names"]:
                return f"Sử dụng sticker bị cấm: `{sticker.name}`"

        if rules["gif_keys"] or rules["gif_names"]:
            for att in attachments:
                if not GifParser.is_gif_attachment(att):
                    continue
                fname = (getattr(att, "filename", "") or "").lower()
                size = getattr(att, "size", 0) or 0
                if fname and fname in rules["gif_names"]:
                    return f"Gửi GIF bị cấm: `{att.filename}`"
                if fname and size and f"file:{size}:{fname}" in rules["gif_keys"]:
                    return f"Gửi GIF bị cấm: `{att.filename}`"
                att_url = getattr(att, "url", None)
                if att_url:
                    parsed = GifParser.parse_url(att_url)
                    if parsed and parsed[0] in rules["gif_keys"]:
                        return f"Gửi GIF bị cấm: `{att.filename or parsed[1]}`"

            for emb in embeds:
                for emb_url in MessagePayloadExtractor.iter_embed_urls(emb):
                    parsed = GifParser.parse_url(emb_url)
                    if parsed and parsed[0] in rules["gif_keys"]:
                        return f"Gửi GIF bị cấm: {parsed[1]}"

            for text in contents:
                for raw_url in URL_RE.findall(text):
                    parsed = GifParser.parse_url(raw_url)
                    if parsed and parsed[0] in rules["gif_keys"]:
                        return f"Gửi GIF bị cấm: {parsed[1]}"

        if not contents:
            return None

        combined_content = "\n".join(contents)

        if rules.get("block_invites") and INVITE_RE.search(combined_content):
            return "Gửi link mời Discord không được phép"

        for name, emote_id in CUSTOM_EMOTE_RE.findall(combined_content):
            if emote_id in rules["emote_ids"] or name.lower() in rules["emote_names"]:
                return f"Sử dụng emote bị cấm: `:{name}:`"

        norm_content = combined_content.replace("\ufe0f", "")
        for u_val, u_label in rules["unicode_emotes"]:
            if u_val and u_val in norm_content:
                return f"Sử dụng emote bị cấm: {u_label}"

        text_only = ZERO_WIDTH_RE.sub("", CUSTOM_EMOTE_RE.sub(" ", combined_content))
        deobfuscated = WordFilter.deobfuscate(text_only)
        for label, pattern in rules["word_patterns"]:
            if pattern.search(text_only) or pattern.search(deobfuscated):
                return f"Sử dụng từ ngữ bị cấm: `{label}`"

        return None

    async def find_reaction_violation(self, guild_id: int, emoji: discord.PartialEmoji) -> str | None:
        rules = await self.get_guild_rules(guild_id)
        if emoji.id is not None:
            e_name = emoji.name or ""
            if str(emoji.id) in rules["emote_ids"] or (e_name and e_name.lower() in rules["emote_names"]):
                return f"Thả reaction bị cấm: `:{e_name}:`"
            return None

        norm_name = (emoji.name or "").replace("\ufe0f", "")
        for u_val, u_label in rules["unicode_emotes"]:
            if u_val and u_val == norm_name:
                return f"Thả reaction bị cấm: {u_label}"
        return None

    async def check_spam_burst(self, message: discord.Message) -> str | None:
        if not message.guild:
            return None
        rules = await self.get_guild_rules(message.guild.id)
        limit = rules.get("spam_limit", 0)
        window = rules.get("spam_window", 5)
        if limit <= 0:
            return None

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        if now - self._last_spam_cleanup >= 60.0 or len(self.spam_tracker) > 256:
            self._prune_spam_tracker(now, max(float(window), 60.0))

        dq = self.spam_tracker.setdefault(key, deque())
        cutoff = now - window
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(now)
        if len(dq) >= limit:
            dq.clear()
            return f"Spam tin nhắn liên tục ({limit} tin trong {window} giây)"
        return None

    def _prune_spam_tracker(self, now: float, max_idle: float) -> None:
        self._last_spam_cleanup = now
        stale_keys = [
            k for k, dq in self.spam_tracker.items()
            if not dq or (now - dq[-1]) > max_idle
        ]
        for k in stale_keys:
            self.spam_tracker.pop(k, None)

    async def evaluate_message(self, message: discord.Message) -> str | None:
        if not message.guild:
            return None

        msg_id = getattr(message, "id", None)
        now = time.monotonic()
        if isinstance(msg_id, int):
            cached = self.verdict_cache.get(msg_id)
            if cached is not None:
                ts, cached_reason = cached
                if now - ts <= 30.0:
                    self.verdict_cache.move_to_end(msg_id)
                    return cached_reason
                self.verdict_cache.pop(msg_id, None)

        reason = await self.find_violation(message)
        if reason is None:
            reason = await self.check_spam_burst(message)

        if isinstance(msg_id, int):
            self.verdict_cache[msg_id] = (now, reason)
            while len(self.verdict_cache) > 512:
                self.verdict_cache.popitem(last=False)

        return reason

    async def mute_member(
        self,
        guild: discord.Guild,
        target: discord.Member | discord.User,
        minutes: int,
        reason: str,
    ) -> tuple[bool, str]:
        member = target if isinstance(target, discord.Member) else guild.get_member(target.id)
        if not member:
            return False, "Không tìm thấy thành viên trong máy chủ."
        try:
            await member.timeout(timedelta(minutes=minutes), reason=reason)
            return True, ""
        except discord.Forbidden:
            return False, "LuLu thiếu quyền **Moderate Members** hoặc vai trò của thành viên này cao hơn LuLu."
        except discord.HTTPException as e:
            return False, f"Lỗi Discord API khi mute: {e}"

    async def ban_member(
        self,
        guild: discord.Guild,
        target: discord.Member | discord.User,
        reason: str,
    ) -> tuple[bool, str]:
        try:
            await guild.ban(target, reason=reason, delete_message_seconds=0)
            return True, ""
        except discord.Forbidden:
            return False, "LuLu thiếu quyền **Ban Members** hoặc vai trò của thành viên này cao hơn LuLu."
        except discord.HTTPException as e:
            return False, f"Lỗi Discord API khi ban: {e}"

    @staticmethod
    def build_warn_message(target: discord.Member | discord.User, reason: str) -> str:
        lower = (reason or "").lower()
        if lower.startswith("spam"):
            return f"Chỉ huy {target.mention}, đừng spam tin nhắn liên tục thế ạ ({reason})!"
        if "link mời" in lower:
            return f"Chỉ huy {target.mention}, không được gửi link mời Discord ở đây đâu ạ!"
        return f"Chỉ huy {target.mention}, đừng có gửi mấy cái biến thái như thế nữa!"

    async def send_mod_log(
        self,
        guild: discord.Guild,
        title: str,
        fields: list[tuple[str, str]],
        color: discord.Color = discord.Color.orange(),
    ) -> None:
        rules = await self.get_guild_rules(guild.id)
        raw_cid = str(rules.get("mod_log_channel_id") or "").strip()
        if not raw_cid.isdigit():
            return
        log_channel = guild.get_channel(int(raw_cid))
        if not log_channel or not hasattr(log_channel, "send"):
            return
        embed = discord.Embed(title=title, color=color)
        for name, value in fields:
            clean_val = (value or "").strip() or "(trống)"
            if len(clean_val) > 1024:
                clean_val = clean_val[:1021] + "..."
            embed.add_field(name=name, value=clean_val, inline=False)
        try:
            await log_channel.send(embed=embed)
        except discord.DiscordException:
            pass

    async def record_warn_and_punish(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        target: discord.Member | discord.User,
        reason: str,
        warn_message: str | None = None,
        extra_log_fields: list[tuple[str, str]] | None = None,
    ) -> None:
        warn_count = await asyncio.to_thread(
            db.add_warning,
            str(guild.id),
            str(target.id),
            reason,
            str(self.bot.user.id) if self.bot.user else "auto",
        )
        rules = await self.get_guild_rules(guild.id)
        max_warnings = rules["max_warnings"]
        mute_minutes = rules["mute_minutes"]
        msg_text = warn_message or self.build_warn_message(target, reason)
        punish_status = f"Cảnh cáo {warn_count}/{max_warnings}"
        log_color = discord.Color.orange()

        if warn_count >= max_warnings:
            mute_reason = f"Đạt giới hạn {max_warnings} lần cảnh cáo ({reason})"
            muted, mute_err = await self.mute_member(guild, target, mute_minutes, mute_reason)
            if muted:
                await asyncio.to_thread(db.clear_active_warnings, str(guild.id), str(target.id))
                await channel.send(f"Em đã khóa mõm chỉ huy {target.mention} trong {mute_minutes} phút")
                punish_status = f"Đạt {warn_count}/{max_warnings} → Tự động Mute {mute_minutes} phút"
                log_color = discord.Color.red()
            else:
                await channel.send(f"{msg_text} Lulu vẫn chưa thể khóa mõm anh {mute_err}...")
                punish_status = f"Đạt {warn_count}/{max_warnings} → Mute thất bại ({mute_err})"
        else:
            await channel.send(msg_text)

        log_fields: list[tuple[str, str]] = [
            ("Thành viên", f"{target.mention} (`{target.id}`)"),
            ("Kênh", getattr(channel, "mention", str(getattr(channel, "name", "?")))),
            ("Lý do", reason),
            ("Xử lý", punish_status),
        ]
        if extra_log_fields:
            log_fields.extend(extra_log_fields)
        await self.send_mod_log(guild, "Nhật ký kiểm duyệt", log_fields, color=log_color)

    async def handle_violation(self, message: discord.Message, reason: str) -> None:
        guild = message.guild
        if not guild:
            return
        snippet = (getattr(message, "clean_content", None) or getattr(message, "content", "") or "").strip()
        if len(snippet) > 300:
            snippet = snippet[:297] + "..."
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        extra_fields = [("Nội dung tin nhắn", snippet)] if snippet else None
        await self.record_warn_and_punish(
            guild,
            message.channel,
            message.author,
            reason,
            extra_log_fields=extra_fields,
        )
