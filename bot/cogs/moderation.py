import asyncio
from collections import deque
from datetime import timedelta
import os
import re
import time
import unicodedata
import discord
from discord.ext import commands
from dotenv import load_dotenv

from data import db

load_dotenv()

raw_commander = os.getenv('COMMANDER_ID', '').strip().strip('"').strip("'")
COMMANDER_ID = int(raw_commander) if raw_commander.isdigit() else None

CUSTOM_EMOTE_RE = re.compile(r'<a?:([a-zA-Z0-9_]+):(\d+)>')
URL_RE = re.compile(r'https?://[^\s<>()]+', re.IGNORECASE)
ZERO_WIDTH_RE = re.compile(r'[\u200b-\u200f\u202a-\u202e\ufeff]')
INLINE_SEP_RE = re.compile(r'(?<=\w)[._\-*|`~]+(?=\w)')
INVITE_RE = re.compile(
    r'(?:https?://)?(?:www\.)?(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)/[a-zA-Z0-9-]+',
    re.IGNORECASE,
)
TENOR_VIEW_RE = re.compile(r'^https?://(?:www\.)?tenor\.com/view/(?:[^/?#\s]*-)?(\d+)', re.IGNORECASE)
TENOR_MEDIA_RE = re.compile(r'^https?://(?:media\d*|c)\.tenor\.com/([^/?#\s]+)/', re.IGNORECASE)
GIPHY_PAGE_RE = re.compile(r'^https?://(?:www\.)?giphy\.com/gifs/(?:[^/?#\s]*-)?([a-zA-Z0-9]+)', re.IGNORECASE)
GIPHY_MEDIA_RE = re.compile(r'^https?://(?:media\d*\.)?giphy\.com/media/(?:v\d+\.[^/]+/)?([a-zA-Z0-9]+)/', re.IGNORECASE)
GIPHY_I_RE = re.compile(r'^https?://i\.giphy\.com/(?:media/)?([a-zA-Z0-9]+)\.', re.IGNORECASE)


def _normalize_url(raw_url: str) -> str:
    clean = raw_url.strip().strip("<>").rstrip(".,!?)")
    base = clean.split("?", 1)[0].split("#", 1)[0]
    if "://media.discordapp.net/" in base.lower():
        base = re.sub(r'://media\.discordapp\.net/', '://cdn.discordapp.com/', base, flags=re.IGNORECASE)
    return base


def _parse_gif_url(raw_url: str) -> tuple[str, str] | None:
    """Chuẩn hóa URL GIF (Tenor, Giphy, Discord CDN, link .gif) thành (item_value, display_label)."""
    norm = _normalize_url(raw_url)
    if not norm.lower().startswith(("http://", "https://")):
        return None

    m = TENOR_VIEW_RE.match(norm)
    if m:
        return f"tenor:{m.group(1)}", norm

    m = TENOR_MEDIA_RE.match(norm)
    if m:
        return f"tenor_media:{m.group(1)}", norm

    for pat in (GIPHY_PAGE_RE, GIPHY_MEDIA_RE, GIPHY_I_RE):
        m = pat.match(norm)
        if m:
            return f"giphy:{m.group(1)}", norm

    return f"url:{norm.lower()}", norm


def _is_gif_attachment(att) -> bool:
    fname = (getattr(att, "filename", "") or "").lower()
    ctype = (getattr(att, "content_type", "") or "").lower()
    return fname.endswith(".gif") or "gif" in ctype


def _split_unicode_emojis(token: str) -> list[str]:
    """Tách chuỗi gồm nhiều emoji Unicode viết liền nhau thành từng emoji độc lập."""
    clusters: list[str] = []
    i = 0
    n = len(token)
    while i < n:
        ch = token[i]
        o = ord(ch)
        if 0x1F1E6 <= o <= 0x1F1FF and i + 1 < n and 0x1F1E6 <= ord(token[i + 1]) <= 0x1F1FF:
            clusters.append(token[i:i + 2])
            i += 2
            continue
        cluster = ch
        i += 1
        while i < n:
            nxt = token[i]
            no = ord(nxt)
            if nxt in ("\ufe0f", "\ufe0e", "\u20e3") or (0x1F3FB <= no <= 0x1F3FF):
                cluster += nxt
                i += 1
            elif nxt == "\u200d" and i + 1 < n:
                cluster += nxt + token[i + 1]
                i += 2
            else:
                break
        clusters.append(cluster)
    return clusters


def _is_emoji_cluster(cluster: str) -> bool:
    for ch in cluster:
        o = ord(ch)
        if ch == "\u20e3" or (0x1F1E6 <= o <= 0x1F1FF):
            return True
        if o > 127 and unicodedata.category(ch)[0] == "S":
            return True
    return False


def _extract_emote_targets(raw_text: str, allow_plain_names: bool = True) -> list[tuple[str, str]]:
    """Trích xuất nhiều emote/emoji từ một chuỗi (hỗ trợ viết liền, cách khoảng trắng, dấu phẩy hoặc xuống dòng)."""
    targets: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(val: str, label: str) -> None:
        if val not in seen:
            seen.add(val)
            targets.append((val, label))

    cleaned_text = URL_RE.sub(" ", raw_text)

    for m in CUSTOM_EMOTE_RE.finditer(cleaned_text):
        name, emote_id = m.group(1), m.group(2)
        add(f"id:{emote_id}", f":{name}: (ID: {emote_id})")

    remaining = CUSTOM_EMOTE_RE.sub(" ", cleaned_text)

    named_re = re.compile(r':([a-zA-Z0-9_]+):')
    for m in named_re.finditer(remaining):
        name = m.group(1)
        add(f"name:{name.lower()}", f":{name}:")

    remaining = named_re.sub(" ", remaining)

    for part in re.split(r'[\s,;]+', remaining):
        part = part.strip()
        if not part:
            continue
        if part.isdigit() and len(part) >= 15:
            add(f"id:{part}", f"Emote ID: {part}")
        elif allow_plain_names and part.isascii() and re.fullmatch(r'[a-zA-Z0-9_]+', part):
            add(f"name:{part.lower()}", f":{part}:")
        else:
            for cluster in _split_unicode_emojis(part):
                if not _is_emoji_cluster(cluster):
                    continue
                norm = cluster.replace("\ufe0f", "")
                if norm:
                    add(f"unicode:{norm}", cluster)

    return targets


def _format_batch_reply(lines: list[str], limit: int = 1900) -> str:
    text = "\n".join(lines)
    if len(text) > limit:
        return text[:limit].rstrip() + "..."
    return text


def _compile_word_pattern(word: str) -> re.Pattern:
    """Biên dịch regex bắt từ/cụm từ bị cấm theo ranh giới từ để tránh bắt nhầm từ ghép."""
    clean = word.strip()
    parts = [re.escape(p) for p in clean.split()]
    escaped = r"\s+".join(parts)
    prefix = r"(?<!\w)" if (clean[0].isalnum() or clean[0] == "_") else ""
    suffix = r"(?!\w)" if (clean[-1].isalnum() or clean[-1] == "_") else ""
    return re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE | re.UNICODE)


def _deobfuscate_text(text: str) -> str:
    """Loại bỏ ký tự ẩn và dấu phân tách lách luật xen giữa các ký tự trong một từ."""
    no_zw = ZERO_WIDTH_RE.sub("", text)
    no_urls = URL_RE.sub(" ", no_zw)
    return INLINE_SEP_RE.sub("", no_urls)


def _add_chunked_fields(
    embed: discord.Embed,
    title: str,
    entries: list[str],
    chunk_limit: int = 950,
) -> None:
    if not entries:
        embed.add_field(name=f"{title} (0)", value="*Trống*", inline=False)
        return

    chunks: list[str] = []
    current = ""
    for item in entries:
        addition = f", {item}" if current else item
        if len(current) + len(addition) > chunk_limit:
            chunks.append(current)
            current = item
        else:
            current += addition
    if current:
        chunks.append(current)

    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        field_name = f"{title} ({len(entries)})" if total == 1 else f"{title} ({idx}/{total})"
        embed.add_field(name=field_name, value=chunk, inline=False)


class Moderation(commands.Cog):
    """Cog quản trị máy chủ: lọc từ/emote/sticker cấm, cảnh cáo, xóa tin nhắn và ban thành viên."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.commander_id = COMMANDER_ID
        self._filter_cache: dict[int, dict] = {}
        self._spam_tracker: dict[tuple[int, int], deque[float]] = {}

    async def cog_load(self):
        await asyncio.to_thread(db.init_db)

    def _is_commander(self, author: discord.User | discord.Member) -> bool:
        """Xác định xem người dùng có phải là Chỉ huy Kett hay không."""
        if self.commander_id:
            return author.id == self.commander_id
        name_lower = author.name.lower()
        display_lower = author.display_name.lower()
        return "kett" in name_lower or "kett" in display_lower

    def _is_admin(self, member: discord.User | discord.Member) -> bool:
        """Kiểm tra quyền quản trị: Chỉ huy Kett, chủ server, Administrator hoặc Ban Members."""
        if self._is_commander(member):
            return True
        if isinstance(member, discord.Member):
            if member.id == member.guild.owner_id:
                return True
            perms = member.guild_permissions
            return perms.administrator or perms.ban_members
        return False

    def _is_exempt(self, member: discord.User | discord.Member) -> bool:
        """Miễn trừ kiểm duyệt tự động cho Bot, Chỉ huy Kett và Quản trị viên."""
        if member.bot:
            return True
        return self._is_admin(member)

    def _invalidate_cache(self, guild_id: int) -> None:
        self._filter_cache.pop(guild_id, None)

    async def _get_guild_rules(self, guild_id: int) -> dict:
        """Nạp danh sách cấm và ngưỡng cảnh cáo của server (có cache trong RAM)."""
        cached = self._filter_cache.get(guild_id)
        if cached is not None:
            return cached

        gid_str = str(guild_id)
        items, mod_cfg = await asyncio.gather(
            asyncio.to_thread(db.list_banned_items, gid_str),
            asyncio.to_thread(db.get_guild_mod_settings, gid_str),
        )
        max_warnings = mod_cfg["max_warnings"]
        mute_minutes = mod_cfg["mute_minutes"]
        spam_limit = mod_cfg["spam_limit"]
        spam_window = mod_cfg["spam_window"]
        block_invites = mod_cfg["block_invites"]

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
                    word_patterns.append((label, _compile_word_pattern(ival)))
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
            "max_warnings": max_warnings,
            "mute_minutes": mute_minutes,
            "spam_limit": spam_limit,
            "spam_window": spam_window,
            "block_invites": block_invites,
        }
        self._filter_cache[guild_id] = rules
        return rules

    @staticmethod
    def _extract_message_payload(message: discord.Message) -> tuple[list[str], list, list, list]:
        """Trích xuất nội dung văn bản, sticker, tệp đính kèm và embed từ tin nhắn gốc lẫn tin nhắn forward."""
        contents: list[str] = []
        stickers: list = []
        attachments: list = []
        embeds: list = []

        if message.content:
            contents.append(message.content)
        if message.stickers:
            stickers.extend(message.stickers)
        if getattr(message, "attachments", None):
            attachments.extend(message.attachments)
        if getattr(message, "embeds", None):
            embeds.extend(message.embeds)

        snapshots = getattr(message, "message_snapshots", None) or []
        for snap in snapshots:
            snap_content = getattr(snap, "content", None)
            if snap_content:
                contents.append(snap_content)
            snap_stickers = getattr(snap, "stickers", None)
            if snap_stickers:
                stickers.extend(snap_stickers)
            snap_atts = getattr(snap, "attachments", None)
            if snap_atts:
                attachments.extend(snap_atts)
            snap_embeds = getattr(snap, "embeds", None)
            if snap_embeds:
                embeds.extend(snap_embeds)

        if not snapshots and message.reference and getattr(message.reference, "type", None) == discord.MessageReferenceType.forward:
            ref_cached = getattr(message.reference, "cached_message", None)
            if ref_cached:
                if ref_cached.content:
                    contents.append(ref_cached.content)
                if ref_cached.stickers:
                    stickers.extend(ref_cached.stickers)
                if getattr(ref_cached, "attachments", None):
                    attachments.extend(ref_cached.attachments)
                if getattr(ref_cached, "embeds", None):
                    embeds.extend(ref_cached.embeds)

        return contents, stickers, attachments, embeds

    @staticmethod
    def _iter_embed_urls(embed) -> list[str]:
        urls: list[str] = []
        if getattr(embed, "url", None):
            urls.append(embed.url)
        for attr in ("image", "thumbnail", "video"):
            media = getattr(embed, attr, None)
            media_url = getattr(media, "url", None) if media else None
            if media_url:
                urls.append(media_url)
        return urls

    async def find_violation(self, message: discord.Message) -> str | None:
        """Kiểm tra tin nhắn (kể cả nội dung forward) có chứa sticker, GIF, emote hoặc từ bị cấm không."""
        if not message.guild:
            return None

        rules = await self._get_guild_rules(message.guild.id)
        contents, stickers, attachments, embeds = self._extract_message_payload(message)

        for sticker in stickers:
            if str(sticker.id) in rules["sticker_ids"] or sticker.name.lower() in rules["sticker_names"]:
                return f"Sử dụng sticker bị cấm: `{sticker.name}`"

        if rules["gif_keys"] or rules["gif_names"]:
            for att in attachments:
                if not _is_gif_attachment(att):
                    continue
                fname = (getattr(att, "filename", "") or "").lower()
                size = getattr(att, "size", 0) or 0
                if fname and fname in rules["gif_names"]:
                    return f"Gửi GIF bị cấm: `{att.filename}`"
                if fname and size and f"file:{size}:{fname}" in rules["gif_keys"]:
                    return f"Gửi GIF bị cấm: `{att.filename}`"
                att_url = getattr(att, "url", None)
                if att_url:
                    parsed = _parse_gif_url(att_url)
                    if parsed and parsed[0] in rules["gif_keys"]:
                        return f"Gửi GIF bị cấm: `{att.filename or parsed[1]}`"

            for emb in embeds:
                for emb_url in self._iter_embed_urls(emb):
                    parsed = _parse_gif_url(emb_url)
                    if parsed and parsed[0] in rules["gif_keys"]:
                        return f"Gửi GIF bị cấm: {parsed[1]}"

            for text in contents:
                for raw_url in URL_RE.findall(text):
                    parsed = _parse_gif_url(raw_url)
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
        deobfuscated = _deobfuscate_text(text_only)
        for label, pattern in rules["word_patterns"]:
            if pattern.search(text_only) or pattern.search(deobfuscated):
                return f"Sử dụng từ ngữ bị cấm: `{label}`"

        return None

    async def _mute_member_with_reason(
        self,
        guild: discord.Guild,
        target: discord.Member | discord.User,
        minutes: int,
        reason: str,
    ) -> tuple[bool, str]:
        """Thực hiện mute (timeout) thành viên và trả về (thành_công, thông_báo_lỗi_nếu_có)."""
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

    async def _ban_member_with_reason(
        self,
        guild: discord.Guild,
        target: discord.Member | discord.User,
        reason: str,
    ) -> tuple[bool, str]:
        """Thực hiện ban thành viên và trả về (thành_công, thông_báo_lỗi_nếu_có)."""
        try:
            await guild.ban(target, reason=reason, delete_message_seconds=0)
            return True, ""
        except discord.Forbidden:
            return False, "LuLu thiếu quyền **Ban Members** hoặc vai trò của thành viên này cao hơn LuLu."
        except discord.HTTPException as e:
            return False, f"Lỗi Discord API khi ban: {e}"

    async def _record_warn_and_punish(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        target: discord.Member | discord.User,
        reason: str,
        warn_message: str | None = None,
    ) -> None:
        """Ghi nhận cảnh cáo, gửi thông báo nhắc nhở hoặc mute khi đạt ngưỡng."""
        warn_count = await asyncio.to_thread(
            db.add_warning,
            str(guild.id),
            str(target.id),
            reason,
            str(self.bot.user.id) if self.bot.user else "auto",
        )
        rules = await self._get_guild_rules(guild.id)
        max_warnings = rules["max_warnings"]
        mute_minutes = rules["mute_minutes"]
        msg_text = warn_message or f"Chỉ huy {target.mention}, đừng có gửi mấy cái biến thái như thế nữa!"

        if warn_count >= max_warnings:
            mute_reason = f"Đạt giới hạn {max_warnings} lần cảnh cáo ({reason})"
            muted, mute_err = await self._mute_member_with_reason(guild, target, mute_minutes, mute_reason)
            if muted:
                await asyncio.to_thread(db.clear_active_warnings, str(guild.id), str(target.id))
                await channel.send(
                    f"Em đã khóa mõm chỉ huy {target.mention} trong {mute_minutes} phút"
                )
            else:
                await channel.send(
                    f"{msg_text} Lulu vẫn chưa thể khóa mõm anh {mute_err}..."
                )
        else:
            await channel.send(msg_text)

    async def _handle_violation(self, message: discord.Message, reason: str) -> None:
        """Xóa tin nhắn vi phạm, gửi cảnh cáo trực tiếp và mute nếu vượt ngưỡng."""
        guild = message.guild
        author = message.author
        if not guild:
            return

        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

        await self._record_warn_and_punish(guild, message.channel, author, reason)

    async def _find_reaction_violation(self, guild_id: int, emoji: discord.PartialEmoji) -> str | None:
        """Kiểm tra reaction có sử dụng emote hoặc emoji bị cấm không."""
        rules = await self._get_guild_rules(guild_id)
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

    async def _check_spam_burst(self, message: discord.Message) -> str | None:
        if not message.guild:
            return None
        rules = await self._get_guild_rules(message.guild.id)
        limit = rules.get("spam_limit", 0)
        window = rules.get("spam_window", 5)
        if limit <= 0:
            return None

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        dq = self._spam_tracker.setdefault(key, deque())
        cutoff = now - window
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(now)
        if len(dq) >= limit:
            dq.clear()
            return f"Spam tin nhắn liên tục ({limit} tin trong {window} giây)"
        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or self._is_exempt(message.author):
            return

        reason = await self.find_violation(message)
        if reason:
            await self._handle_violation(message, reason)
            return

        spam_reason = await self._check_spam_burst(message)
        if spam_reason:
            await self._handle_violation(message, spam_reason)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if not after.guild or self._is_exempt(after.author):
            return
        if before.content == after.content and before.stickers == after.stickers:
            return

        reason = await self.find_violation(after)
        if reason:
            await self._handle_violation(after, reason)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if not payload.guild_id:
            return
        if self.bot.user and payload.user_id == self.bot.user.id:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        member = payload.member or guild.get_member(payload.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(payload.user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

        if self._is_exempt(member):
            return

        reason = await self._find_reaction_violation(guild.id, payload.emoji)
        if not reason:
            return

        channel = self.bot.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(payload.channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

        if hasattr(channel, "get_partial_message"):
            try:
                partial_msg = channel.get_partial_message(payload.message_id)
                await partial_msg.remove_reaction(payload.emoji, member)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        if isinstance(channel, discord.abc.Messageable):
            await self._record_warn_and_punish(
                guild,
                channel,
                member,
                reason,
                warn_message=f"Chỉ huy {member.mention}, đừng có dùng mấy cái emoji biến thái đó để react tin nhắn nữa!",
            )

    async def _require_admin(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            await ctx.reply("Lệnh quản trị chỉ hoạt động bên trong máy chủ thôi ạ.")
            return False
        if not self._is_admin(ctx.author):
            await ctx.reply("Dạ, chỉ có Chỉ huy Kett hoặc Quản trị viên mới có quyền dùng lệnh quản trị này thôi ạ.")
            return False
        return True

    @commands.hybrid_command(name='banword')
    async def ban_word(self, ctx: commands.Context, *, word: str = ""):
        """Thêm từ hoặc cụm từ vào danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        clean_word = word.strip()
        if not clean_word:
            await ctx.reply("Chỉ huy vui lòng nhập từ cần cấm, ví dụ: `!banword từ_xấu`")
            return

        added = await asyncio.to_thread(
            db.add_banned_item,
            str(ctx.guild.id),
            "word",
            clean_word.lower(),
            clean_word,
            str(ctx.author.id),
        )
        self._invalidate_cache(ctx.guild.id)

        if added:
            await ctx.reply(f"Dạ, em đã thêm từ `{clean_word}` vào danh sách cấm của máy chủ rồi ạ!")
        else:
            await ctx.reply(f"Từ `{clean_word}` đã có sẵn trong danh sách cấm từ trước rồi ạ.")

    @commands.hybrid_command(name='unbanword')
    async def unban_word(self, ctx: commands.Context, *, word: str = ""):
        """Gỡ từ hoặc cụm từ khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        clean_word = word.strip()
        if not clean_word:
            await ctx.reply("Chỉ huy vui lòng nhập từ cần gỡ, ví dụ: `!unbanword từ_xấu`")
            return

        removed = await asyncio.to_thread(
            db.remove_banned_item, str(ctx.guild.id), "word", clean_word.lower()
        )
        self._invalidate_cache(ctx.guild.id)

        if removed:
            await ctx.reply(f"Dạ, em đã gỡ `{clean_word}` khỏi danh sách từ cấm rồi ạ.")
        else:
            await ctx.reply(f"Không tìm thấy từ `{clean_word}` trong danh sách từ cấm.")

    async def _resolve_emotes(self, ctx: commands.Context, emotes_text: str) -> list[tuple[str, str]]:
        """Trích xuất danh sách emote từ tham số nhập vào hoặc từ tin nhắn được reply."""
        clean_text = emotes_text.strip()
        if clean_text:
            return _extract_emote_targets(clean_text)

        if ctx.message.reference and ctx.message.reference.message_id:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                ref_contents, _, _, _ = self._extract_message_payload(ref_msg)
                if ref_contents:
                    return _extract_emote_targets(" ".join(ref_contents), allow_plain_names=False)
            except Exception:
                pass
        return []

    @commands.hybrid_command(name='banemote')
    async def ban_emote(self, ctx: commands.Context, *, emotes_text: str = ""):
        """Thêm một hoặc nhiều emote (custom emote hoặc emoji mặc định) vào danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_emotes(ctx, emotes_text)
        if not targets:
            await ctx.reply("Chỉ huy hãy gửi kèm một hoặc nhiều emote muốn cấm, ví dụ: `!banemote <emote1> <emote2>` (hoặc reply tin nhắn chứa emote).")
            return

        added_labels = []
        existed_labels = []
        for val, label in targets:
            added = await asyncio.to_thread(
                db.add_banned_item,
                str(ctx.guild.id),
                "emote",
                val,
                label,
                str(ctx.author.id),
            )
            if added:
                added_labels.append(label)
            else:
                existed_labels.append(label)

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if added_labels:
            parts.append(f"Đã thêm {len(added_labels)} emote cấm: " + ", ".join(added_labels))
        if existed_labels:
            parts.append("Đã có sẵn trong danh sách: " + ", ".join(existed_labels))
        await ctx.reply(_format_batch_reply(parts) if parts else "Không nhận diện được emote hợp lệ.")

    @commands.hybrid_command(name='unbanemote')
    async def unban_emote(self, ctx: commands.Context, *, emotes_text: str = ""):
        """Gỡ một hoặc nhiều emote khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_emotes(ctx, emotes_text)
        if not targets:
            await ctx.reply("Chỉ huy hãy nhập một hoặc nhiều emote/ID emote cần gỡ, ví dụ: `!unbanemote <emote1> <emote2>`")
            return

        removed_labels = []
        not_found = []
        current_items = await asyncio.to_thread(db.list_banned_items, str(ctx.guild.id), "emote")

        for val, label in targets:
            removed = await asyncio.to_thread(db.remove_banned_item, str(ctx.guild.id), "emote", val)
            if not removed and val.startswith("name:"):
                target_name = val[5:]
                for item in current_items:
                    if f":{target_name}:" in item["display_label"].lower():
                        removed = await asyncio.to_thread(
                            db.remove_banned_item, str(ctx.guild.id), "emote", item["item_value"]
                        )
                        if removed:
                            label = item["display_label"]
                            break
            if removed:
                removed_labels.append(label)
            else:
                not_found.append(label)

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if removed_labels:
            parts.append(f"Đã gỡ {len(removed_labels)} emote cấm: " + ", ".join(removed_labels))
        if not_found:
            parts.append("Không tìm thấy trong danh sách: " + ", ".join(not_found))
        await ctx.reply(_format_batch_reply(parts) if parts else "Không nhận diện được emote hợp lệ.")

    async def _resolve_stickers(self, ctx: commands.Context, arg: str) -> list[tuple[str, str]]:
        """Trích xuất sticker từ tin nhắn lệnh, tin nhắn được reply hoặc từ ID/tên."""
        targets: list[tuple[str, str]] = []
        if ctx.message.stickers:
            for s in ctx.message.stickers:
                targets.append((f"id:{s.id}", f"{s.name} (ID: {s.id})"))
            return targets

        clean_arg = arg.strip()
        if not clean_arg and ctx.message.reference and ctx.message.reference.message_id:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                _, ref_stickers, _, _ = self._extract_message_payload(ref_msg)
                for s in ref_stickers:
                    targets.append((f"id:{s.id}", f"{s.name} (ID: {s.id})"))
                if targets:
                    return targets
            except Exception:
                pass

        if clean_arg:
            if clean_arg.isdigit() and len(clean_arg) >= 10:
                targets.append((f"id:{clean_arg}", f"Sticker ID: {clean_arg}"))
            else:
                targets.append((f"name:{clean_arg.lower()}", clean_arg))
        return targets

    @commands.hybrid_command(name='bansticker')
    async def ban_sticker(self, ctx: commands.Context, *, arg: str = ""):
        """Cấm sticker (bằng cách reply tin nhắn chứa sticker hoặc nhập ID/tên sticker)."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_stickers(ctx, arg)
        if not targets:
            await ctx.reply(
                "Chỉ huy hãy **reply** vào tin nhắn có sticker rồi gõ `!bansticker`, hoặc nhập tên/ID sticker (VD: `!bansticker Tên Sticker`)."
            )
            return

        added_labels = []
        existed_labels = []
        for val, label in targets:
            added = await asyncio.to_thread(
                db.add_banned_item,
                str(ctx.guild.id),
                "sticker",
                val,
                label,
                str(ctx.author.id),
            )
            if added:
                added_labels.append(f"`{label}`")
            else:
                existed_labels.append(f"`{label}`")

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if added_labels:
            parts.append("Đã thêm sticker cấm: " + ", ".join(added_labels))
        if existed_labels:
            parts.append("Đã có sẵn trong danh sách: " + ", ".join(existed_labels))
        await ctx.reply("\n".join(parts))

    @commands.hybrid_command(name='unbansticker')
    async def unban_sticker(self, ctx: commands.Context, *, arg: str = ""):
        """Gỡ sticker khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_stickers(ctx, arg)
        if not targets:
            await ctx.reply("Chỉ huy hãy **reply** tin nhắn có sticker hoặc nhập ID/tên sticker cần gỡ.")
            return

        current_items = await asyncio.to_thread(db.list_banned_items, str(ctx.guild.id), "sticker")
        removed_labels = []
        not_found = []

        for val, label in targets:
            removed = await asyncio.to_thread(db.remove_banned_item, str(ctx.guild.id), "sticker", val)
            if not removed:
                search_key = val.split(":", 1)[-1].lower()
                for item in current_items:
                    if search_key in item["display_label"].lower() or item["item_value"].endswith(search_key):
                        removed = await asyncio.to_thread(
                            db.remove_banned_item, str(ctx.guild.id), "sticker", item["item_value"]
                        )
                        if removed:
                            label = item["display_label"]
                            break
            if removed:
                removed_labels.append(f"`{label}`")
            else:
                not_found.append(f"`{label}`")

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if removed_labels:
            parts.append("Đã gỡ sticker cấm: " + ", ".join(removed_labels))
        if not_found:
            parts.append("Không tìm thấy trong danh sách: " + ", ".join(not_found))
        await ctx.reply("\n".join(parts))

    async def _resolve_gifs(self, ctx: commands.Context, arg: str) -> list[tuple[str, str]]:
        """Trích xuất nhiều GIF cùng lúc từ file đính kèm, các link/tên/ID trong tham số, hoặc tin nhắn được reply."""
        targets: list[tuple[str, str]] = []
        seen_vals: set[str] = set()

        def add_target(val: str, label: str) -> None:
            if val not in seen_vals:
                seen_vals.add(val)
                targets.append((val, label))

        for att in getattr(ctx.message, "attachments", []) or []:
            if _is_gif_attachment(att):
                fname = (att.filename or "gif").lower()
                size = att.size or 0
                if size and fname:
                    add_target(f"file:{size}:{fname}", f"{att.filename} ({size}B)")
                elif att.url:
                    parsed = _parse_gif_url(att.url)
                    if parsed:
                        add_target(*parsed)

        clean_arg = arg.strip()
        if clean_arg:
            for u in URL_RE.findall(clean_arg):
                parsed = _parse_gif_url(u)
                if parsed:
                    add_target(*parsed)

            remaining = URL_RE.sub(" ", clean_arg)
            for part in re.split(r'[\s,;]+', remaining):
                part = part.strip()
                if not part:
                    continue
                if part.isdigit() and len(part) >= 8:
                    add_target(f"tenor:{part}", f"Tenor ID: {part}")
                else:
                    add_target(f"name:{part.lower()}", part)

        if ctx.message.reference and ctx.message.reference.message_id and not clean_arg:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                ref_contents, _, ref_atts, ref_embeds = self._extract_message_payload(ref_msg)

                for att in ref_atts:
                    if _is_gif_attachment(att):
                        fname = (att.filename or "gif").lower()
                        size = att.size or 0
                        if size and fname:
                            add_target(f"file:{size}:{fname}", f"{att.filename} ({size}B)")
                        elif att.url:
                            parsed = _parse_gif_url(att.url)
                            if parsed:
                                add_target(*parsed)

                found_from_text = False
                for text in ref_contents:
                    for u in URL_RE.findall(text):
                        parsed = _parse_gif_url(u)
                        if parsed:
                            add_target(*parsed)
                            found_from_text = True

                if not found_from_text:
                    for emb in ref_embeds:
                        for emb_url in self._iter_embed_urls(emb):
                            parsed = _parse_gif_url(emb_url)
                            if parsed:
                                add_target(*parsed)
                                break
            except Exception:
                pass

        return targets

    @commands.hybrid_command(name='bangif')
    async def ban_gif(self, ctx: commands.Context, *, arg: str = ""):
        """Cấm một hoặc nhiều GIF cùng lúc (reply tin nhắn, gửi kèm nhiều file .gif, hoặc dán nhiều link Tenor/Giphy)."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_gifs(ctx, arg)
        if not targets:
            await ctx.reply(
                "Chỉ huy hãy **reply** vào tin nhắn chứa GIF rồi gõ `!bangif`, gửi kèm một/nhiều file `.gif`, hoặc dán nhiều link GIF cách nhau bằng khoảng trắng/xuống dòng."
            )
            return

        added_labels = []
        existed_labels = []
        for val, label in targets:
            added = await asyncio.to_thread(
                db.add_banned_item,
                str(ctx.guild.id),
                "gif",
                val,
                label,
                str(ctx.author.id),
            )
            if added:
                added_labels.append(f"`{label}`")
            else:
                existed_labels.append(f"`{label}`")

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if added_labels:
            parts.append(f"Đã thêm {len(added_labels)} GIF cấm: " + ", ".join(added_labels))
        if existed_labels:
            parts.append("Đã có sẵn trong danh sách: " + ", ".join(existed_labels))
        await ctx.reply(_format_batch_reply(parts))

    @commands.hybrid_command(name='unbangif')
    async def unban_gif(self, ctx: commands.Context, *, arg: str = ""):
        """Gỡ một hoặc nhiều GIF khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return

        targets = await self._resolve_gifs(ctx, arg)
        if not targets:
            await ctx.reply("Chỉ huy hãy **reply** vào GIF hoặc nhập một/nhiều link/tên GIF cần gỡ.")
            return

        current_items = await asyncio.to_thread(db.list_banned_items, str(ctx.guild.id), "gif")
        removed_labels = []
        not_found = []

        for val, label in targets:
            removed = await asyncio.to_thread(db.remove_banned_item, str(ctx.guild.id), "gif", val)
            if not removed:
                search_key = val.split(":", 1)[-1].lower()
                for item in current_items:
                    if search_key in item["display_label"].lower() or search_key in item["item_value"].lower():
                        removed = await asyncio.to_thread(
                            db.remove_banned_item, str(ctx.guild.id), "gif", item["item_value"]
                        )
                        if removed:
                            label = item["display_label"]
                            break
            if removed:
                removed_labels.append(f"`{label}`")
            else:
                not_found.append(f"`{label}`")

        self._invalidate_cache(ctx.guild.id)

        parts = []
        if removed_labels:
            parts.append(f"Đã gỡ {len(removed_labels)} GIF cấm: " + ", ".join(removed_labels))
        if not_found:
            parts.append("Không tìm thấy trong danh sách: " + ", ".join(not_found))
        await ctx.reply(_format_batch_reply(parts))

    @commands.hybrid_command(name='banlist')
    async def list_banned(self, ctx: commands.Context):
        """Hiển thị toàn bộ danh sách từ, emote, sticker, GIF đang bị cấm trong server."""
        if not await self._require_admin(ctx):
            return

        if ctx.interaction:
            await ctx.defer()

        items, mod_cfg = await asyncio.gather(
            asyncio.to_thread(db.list_banned_items, str(ctx.guild.id)),
            asyncio.to_thread(db.get_guild_mod_settings, str(ctx.guild.id)),
        )
        max_warn = mod_cfg["max_warnings"]
        mute_mins = mod_cfg["mute_minutes"]
        spam_limit = mod_cfg["spam_limit"]
        spam_window = mod_cfg["spam_window"]
        block_invites = mod_cfg["block_invites"]

        spam_str = f"{spam_limit} tin/{spam_window}s" if spam_limit > 0 else "Tắt"
        invite_str = "Bật" if block_invites else "Tắt"

        words = [f"`{i['display_label']}`" for i in items if i["item_type"] == "word"]
        emotes = [i["display_label"] for i in items if i["item_type"] == "emote"]
        stickers = [f"`{i['display_label']}`" for i in items if i["item_type"] == "sticker"]
        gifs = [f"`{i['display_label']}`" for i in items if i["item_type"] == "gif"]

        embed = discord.Embed(
            title=f"Danh sách kiểm duyệt — {ctx.guild.name}",
            description=(
                f"Ngưỡng: **{max_warn} lần** → Mute **{mute_mins} phút** | "
                f"Anti-spam: **{spam_str}** | Chặn link mời: **{invite_str}**"
            ),
            color=discord.Color.blue(),
        )
        _add_chunked_fields(embed, "Từ bị cấm", words)
        _add_chunked_fields(embed, "Emote bị cấm", emotes)
        _add_chunked_fields(embed, "Sticker bị cấm", stickers)
        _add_chunked_fields(embed, "GIF bị cấm", gifs)

        if len(embed.fields) <= 25 and len(embed) <= 5800:
            await ctx.reply(embed=embed)
            return

        embeds_to_send: list[discord.Embed] = []
        base_embed = discord.Embed(title=embed.title, description=embed.description, color=discord.Color.blue())
        for f in embed.fields:
            if len(base_embed.fields) >= 20 or (len(base_embed) + len(f.name) + len(f.value)) > 5500:
                embeds_to_send.append(base_embed)
                base_embed = discord.Embed(title=f"{embed.title} (tiếp)", color=discord.Color.blue())
            base_embed.add_field(name=f.name, value=f.value, inline=False)
        if base_embed.fields:
            embeds_to_send.append(base_embed)

        for idx, eb in enumerate(embeds_to_send):
            if idx == 0:
                await ctx.reply(embed=eb)
            else:
                await ctx.send(embed=eb)

    @commands.hybrid_command(name='warn')
    async def warn_member(self, ctx: commands.Context, member: discord.Member, *, reason: str = "Vi phạm nội quy máy chủ"):
        """Gửi cảnh cáo thủ công tới thành viên và tự động mute nếu đạt ngưỡng."""
        if not await self._require_admin(ctx):
            return

        if member.id == ctx.author.id:
            await ctx.reply("Chỉ huy không thể tự cảnh cáo chính mình được đâu ạ.")
            return
        if self._is_exempt(member):
            await ctx.reply("Không thể cảnh cáo Bot, Chỉ huy Kett hoặc Quản trị viên ạ.")
            return

        guild_id = str(ctx.guild.id)
        warn_count = await asyncio.to_thread(
            db.add_warning, guild_id, str(member.id), reason, str(ctx.author.id)
        )
        rules = await self._get_guild_rules(ctx.guild.id)
        max_warn = rules["max_warnings"]
        mute_minutes = rules["mute_minutes"]

        if warn_count >= max_warn:
            muted, mute_err = await self._mute_member_with_reason(
                ctx.guild, member, mute_minutes, f"Đạt {max_warn} lần cảnh cáo ({reason})"
            )
            if muted:
                await asyncio.to_thread(db.clear_active_warnings, guild_id, str(member.id))
                await ctx.send(
                    f"Em đã khóa mõm chỉ huy {member.mention} trong {mute_minutes} phút"
                )
            else:
                await ctx.send(
                    f"Chỉ huy {member.mention}, đừng có gửi mấy cái biến thái như thế nữa! *(Chưa thể mute: {mute_err})*"
                )
        else:
            await ctx.send(
                f"Chỉ huy {member.mention}, đừng có gửi mấy cái biến thái như thế nữa!"
            )

    @commands.hybrid_command(name='warns')
    async def view_warnings(self, ctx: commands.Context, member: discord.Member | None = None):
        """Xem số lần và lịch sử cảnh cáo của bản thân hoặc thành viên."""
        if not ctx.guild:
            return

        target = member or ctx.author
        if target.id != ctx.author.id and not self._is_admin(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy hoặc Quản trị viên mới xem được cảnh cáo của người khác ạ.")
            return

        gid = str(ctx.guild.id)
        warnings_list = await asyncio.to_thread(db.get_active_warnings, gid, str(target.id))
        max_warn = await asyncio.to_thread(db.get_guild_max_warnings, gid)

        if not warnings_list:
            await ctx.reply(f"**{target.display_name}** hiện chưa có cảnh cáo nào (0/{max_warn}).")
            return

        lines = [
            f"`#{idx}` {w['reason']} *({w['created_at'].strftime('%d/%m/%Y %H:%M')})*"
            for idx, w in enumerate(warnings_list[-10:], start=1)
        ]
        embed = discord.Embed(
            title=f"Hồ sơ cảnh cáo: {target.display_name} ({len(warnings_list)}/{max_warn})",
            description="\n".join(lines),
            color=discord.Color.orange(),
        )
        await ctx.reply(embed=embed)

    @commands.hybrid_command(name='clearwarn')
    async def clear_warnings(self, ctx: commands.Context, member: discord.Member):
        """Xóa toàn bộ cảnh cáo đang hiệu lực cho một thành viên."""
        if not await self._require_admin(ctx):
            return

        cleared = await asyncio.to_thread(db.clear_active_warnings, str(ctx.guild.id), str(member.id))
        await ctx.reply(f"Dạ, em đã xóa **{cleared}** cảnh cáo cho **{member.display_name}** rồi ạ.")

    @commands.hybrid_command(name='maxwarn')
    async def set_max_warn(self, ctx: commands.Context, count: int | None = None):
        """Xem hoặc thay đổi ngưỡng cảnh cáo tối đa trước khi tự động Mute."""
        if not await self._require_admin(ctx):
            return

        gid = str(ctx.guild.id)
        if count is None:
            curr = await asyncio.to_thread(db.get_guild_max_warnings, gid)
            await ctx.reply(f"Ngưỡng cảnh cáo tự động Mute hiện tại là **{curr} lần**.")
            return

        if count < 1 or count > 20:
            await ctx.reply("Chỉ huy vui lòng chọn số lần cảnh cáo từ `1` đến `20` nhé ạ.")
            return

        await asyncio.to_thread(db.set_guild_max_warnings, gid, count)
        self._invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã cập nhật ngưỡng cảnh cáo tự động Mute thành **{count} lần** rồi ạ!")

    @commands.hybrid_command(name='mutetime')
    async def set_mute_time(self, ctx: commands.Context, minutes: int | None = None):
        """Xem hoặc thay đổi thời gian Mute (phút) khi vượt ngưỡng cảnh cáo."""
        if not await self._require_admin(ctx):
            return

        gid = str(ctx.guild.id)
        if minutes is None:
            curr = await asyncio.to_thread(db.get_guild_mute_minutes, gid)
            await ctx.reply(f"Thời gian tự động Mute hiện tại là **{curr} phút**.")
            return

        if minutes < 1 or minutes > 40320:
            await ctx.reply("Chỉ huy vui lòng chọn thời gian Mute từ `1` đến `40320` phút (28 ngày) nhé ạ.")
            return

        await asyncio.to_thread(db.set_guild_mute_minutes, gid, minutes)
        self._invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã cập nhật thời gian tự động Mute thành **{minutes} phút** rồi ạ!")

    @commands.hybrid_command(name='mute')
    async def mute_member(self, ctx: commands.Context, member: discord.Member, minutes: int | None = None, *, reason: str = "Vi phạm quy định máy chủ"):
        """Mute (timeout) trực tiếp một thành viên trong số phút chỉ định."""
        if not await self._require_admin(ctx):
            return

        if member.id == ctx.author.id or self._is_exempt(member):
            await ctx.reply("Không thể mute Chỉ huy Kett, Quản trị viên hoặc Bot ạ.")
            return

        mute_minutes = minutes if minutes is not None else await asyncio.to_thread(db.get_guild_mute_minutes, str(ctx.guild.id))
        if mute_minutes < 1 or mute_minutes > 40320:
            await ctx.reply("Thời gian mute phải nằm trong khoảng `1` đến `40320` phút ạ.")
            return

        muted, mute_err = await self._mute_member_with_reason(
            ctx.guild, member, mute_minutes, f"Bởi {ctx.author}: {reason}"
        )
        if muted:
            await ctx.send(f"Em đã khóa mõm chỉ huy {member.mention} trong {mute_minutes} phút")
        else:
            await ctx.reply(f"Không thể mute **{member.display_name}**: {mute_err}")

    @commands.hybrid_command(name='unmute')
    async def unmute_member(self, ctx: commands.Context, member: discord.Member):
        """Gỡ Mute (timeout) cho một thành viên."""
        if not await self._require_admin(ctx):
            return

        try:
            await member.timeout(None, reason=f"Gỡ mute bởi {ctx.author}")
            await ctx.reply(f"Đã gỡ mute cho **{member.display_name}** rồi ạ.")
        except discord.Forbidden:
            await ctx.reply("LuLu thiếu quyền **Moderate Members** hoặc vai trò của thành viên này cao hơn LuLu.")
        except discord.HTTPException as e:
            await ctx.reply(f"Lỗi Discord API khi gỡ mute: {e}")

    @commands.hybrid_command(name='ban')
    async def ban_member(self, ctx: commands.Context, member: discord.Member, *, reason: str = "Vi phạm quy định máy chủ"):
        """Ban trực tiếp một thành viên khỏi máy chủ."""
        if not await self._require_admin(ctx):
            return

        if member.id == ctx.author.id:
            await ctx.reply("Chỉ huy không thể tự ban chính mình được đâu ạ.")
            return
        if self._is_commander(member):
            await ctx.reply("Em không bao giờ ban Chỉ huy Kett đâu ạ!")
            return
        if member.id == self.bot.user.id:
            await ctx.reply("Em không thể tự ban chính mình được ạ.")
            return

        banned, ban_err = await self._ban_member_with_reason(
            ctx.guild, member, f"Bởi {ctx.author}: {reason}"
        )
        if banned:
            await asyncio.to_thread(db.clear_active_warnings, str(ctx.guild.id), str(member.id))
            await ctx.reply(f"Đã Ban **{member.display_name}** (`{member.id}`).\n• **Lý do:** {reason}")
        else:
            await ctx.reply(f"Không thể Ban **{member.display_name}**: {ban_err}")

    @commands.hybrid_command(name='unban')
    async def unban_member(self, ctx: commands.Context, user_id: str = ""):
        """Gỡ Ban cho thành viên theo User ID."""
        if not await self._require_admin(ctx):
            return

        clean_id = user_id.strip().strip("<@!>")
        if not clean_id.isdigit():
            await ctx.reply("Chỉ huy vui lòng nhập đúng User ID cần gỡ ban, ví dụ: `!unban 123456789012345678`")
            return

        try:
            user = discord.Object(id=int(clean_id))
            await ctx.guild.unban(user, reason=f"Gỡ ban bởi {ctx.author}")
            await ctx.reply(f"Đã gỡ Ban cho người dùng ID `{clean_id}` rồi ạ.")
        except discord.NotFound:
            await ctx.reply(f"Không tìm thấy người dùng ID `{clean_id}` trong danh sách bị Ban.")
        except discord.Forbidden:
            await ctx.reply("LuLu thiếu quyền **Ban Members** để gỡ Ban.")
        except discord.HTTPException as e:
            await ctx.reply(f"Lỗi Discord API khi gỡ ban: {e}")

    @commands.hybrid_command(name='purge')
    async def purge_messages(self, ctx: commands.Context, amount: int = 0):
        """Xóa nhanh N tin nhắn gần nhất trong kênh (từ 1 đến 100)."""
        if not await self._require_admin(ctx):
            return

        if amount < 1 or amount > 100:
            await ctx.reply("Chỉ huy vui lòng nhập số lượng tin nhắn cần xóa từ `1` đến `100` (VD: `!purge 10`).")
            return

        if ctx.interaction:
            await ctx.defer(ephemeral=True)

        try:
            purge_limit = amount if ctx.interaction else amount + 1
            deleted = await ctx.channel.purge(limit=purge_limit)
            actual_deleted = len(deleted) if ctx.interaction else max(0, len(deleted) - 1)
            if ctx.interaction:
                await ctx.reply(f"Đã dọn dẹp **{actual_deleted}** tin nhắn theo lệnh của {ctx.author.mention}.")
            else:
                msg = await ctx.send(f"Đã dọn dẹp **{actual_deleted}** tin nhắn theo lệnh của {ctx.author.mention}.")
                await asyncio.sleep(4)
                await msg.delete()
        except discord.Forbidden:
            await ctx.reply("LuLu thiếu quyền **Manage Messages** để xóa tin nhắn trong kênh này.")
        except discord.HTTPException as e:
            await ctx.reply(f"Không thể xóa tin nhắn: {e}")

    @commands.hybrid_command(name='antispam')
    async def set_antispam(self, ctx: commands.Context, count: str = "", window: int = 5):
        """Xem hoặc cấu hình chống spam tin nhắn liên tiếp (VD: !antispam 6 5 hoặc !antispam off)."""
        if not await self._require_admin(ctx):
            return

        gid = str(ctx.guild.id)
        clean = count.strip().lower()
        if not clean:
            cfg = await asyncio.to_thread(db.get_guild_mod_settings, gid)
            if cfg["spam_limit"] <= 0:
                await ctx.reply("Chống spam hiện đang **tắt**.")
            else:
                await ctx.reply(
                    f"Chống spam hiện tại: cảnh cáo nếu gửi từ **{cfg['spam_limit']} tin** trong **{cfg['spam_window']} giây**."
                )
            return

        if clean in ("off", "tat", "0", "disable"):
            await asyncio.to_thread(db.set_guild_antispam, gid, 0, 5)
            self._invalidate_cache(ctx.guild.id)
            await ctx.reply("Dạ, em đã **tắt** tính năng chống spam tin nhắn liên tiếp rồi ạ.")
            return

        if not clean.isdigit() or int(clean) < 2 or int(clean) > 50 or window < 1 or window > 60:
            await ctx.reply("Cú pháp hợp lệ: `!antispam <số_tin 2-50> [giây 1-60]` hoặc `!antispam off`.")
            return

        limit_val = int(clean)
        await asyncio.to_thread(db.set_guild_antispam, gid, limit_val, window)
        self._invalidate_cache(ctx.guild.id)
        await ctx.reply(
            f"Dạ, em đã bật chống spam: **{limit_val} tin** trong **{window} giây**."
        )

    @commands.hybrid_command(name='modhelp')
    async def mod_help(self, ctx: commands.Context):
        """Hiển thị hướng dẫn các lệnh quản trị của LuLu."""
        embed = discord.Embed(
            title="Bảng lệnh Quản trị",
            description="Tự động xóa tin nhắn vi phạm, nhắc nhở trực tiếp và Mute khi vượt ngưỡng.",
            color=discord.Color.teal(),
        )
        if self.bot.user:
            embed.set_author(name=self.bot.user.display_name, icon_url=self.bot.user.display_avatar.url)

        embed.add_field(
            name="Bộ lọc nội dung cấm",
            value=(
                "`!banword` / `!unbanword <từ>` — Thêm, gỡ từ cấm\n"
                "`!banemote` / `!unbanemote <emote>` — Thêm, gỡ emote cấm\n"
                "`!bansticker` / `!unbansticker [ID/tên]` — Thêm, gỡ sticker (có thể reply)\n"
                "`!bangif` / `!unbangif [link/tên]` — Thêm, gỡ GIF (có thể reply)\n"
                "`!banlist` — Xem toàn bộ danh sách cấm và cấu hình"
            ),
            inline=False,
        )
        embed.add_field(
            name="Cảnh cáo & Bảo vệ",
            value=(
                "`!warn @user [lý do]` — Cảnh cáo\n"
                "`!warns [@user]` — Xem cảnh cáo\n"
                "`!clearwarn @user` — Xóa cảnh cáo\n"
                "`!maxwarn [số]` — Ngưỡng Mute\n"
                "`!mutetime [phút]` — Thời gian Mute\n"
                "`!antispam [tin] [s]` — Chống spam\n"
                "`!blockinvites [on/off]` — Chặn link mời"
            ),
            inline=True,
        )
        embed.add_field(
            name="Xử lý trực tiếp",
            value=(
                "`!mute @user [phút]` — Mute\n"
                "`!unmute @user` — Gỡ Mute\n"
                "`!ban @user [lý do]` — Ban\n"
                "`!unban <ID>` — Gỡ Ban\n"
                "`!purge <1-100>` — Xóa tin nhắn\n"
                "`!memo [@user]` — Xem/sửa ghi nhớ\n"
                "`!persona` — Quy tắc ứng xử"
            ),
            inline=True,
        )
        embed.set_footer(text="Hỗ trợ cả !lệnh, /lệnh và @LuLu  |  Yêu cầu quyền Quản trị viên hoặc Chỉ huy")
        await ctx.reply(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
