import re
import unicodedata
import discord
from discord.ext import commands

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


def format_batch_reply(lines: list[str], limit: int = 1900) -> str:
    text = "\n".join(lines)
    if len(text) > limit:
        return text[:limit].rstrip() + "..."
    return text


def add_chunked_fields(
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


class WordFilter:
    """Biên dịch và chuẩn hóa văn bản chống lách luật từ ngữ bị cấm."""

    @staticmethod
    def compile_pattern(word: str) -> re.Pattern:
        clean = word.strip()
        parts = [re.escape(p) for p in clean.split()]
        escaped = r"\s+".join(parts)
        prefix = r"(?<!\w)" if (clean[0].isalnum() or clean[0] == "_") else ""
        suffix = r"(?!\w)" if (clean[-1].isalnum() or clean[-1] == "_") else ""
        return re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE | re.UNICODE)

    @staticmethod
    def deobfuscate(text: str) -> str:
        no_zw = ZERO_WIDTH_RE.sub("", text)
        no_urls = URL_RE.sub(" ", no_zw)
        return INLINE_SEP_RE.sub("", no_urls)


class MessagePayloadExtractor:
    """Trích xuất văn bản, sticker, tệp đính kèm và embed từ tin nhắn gốc lẫn tin nhắn forward."""

    @staticmethod
    def extract(message: discord.Message) -> tuple[list[str], list, list, list]:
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
    def iter_embed_urls(embed) -> list[str]:
        urls: list[str] = []
        if getattr(embed, "url", None):
            urls.append(embed.url)
        for attr in ("image", "thumbnail", "video"):
            media = getattr(embed, attr, None)
            media_url = getattr(media, "url", None) if media else None
            if media_url:
                urls.append(media_url)
        return urls


class EmoteParser:
    """Phân tích và tách nhiều custom emote hoặc Unicode emoji từ chuỗi đầu vào hoặc reply."""

    @staticmethod
    def split_unicode_emojis(token: str) -> list[str]:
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

    @staticmethod
    def is_emoji_cluster(cluster: str) -> bool:
        for ch in cluster:
            o = ord(ch)
            if ch == "\u20e3" or (0x1F1E6 <= o <= 0x1F1FF):
                return True
            if o > 127 and unicodedata.category(ch)[0] == "S":
                return True
        return False

    @classmethod
    def extract_targets(cls, raw_text: str, allow_plain_names: bool = True) -> list[tuple[str, str]]:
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
                for cluster in cls.split_unicode_emojis(part):
                    if not cls.is_emoji_cluster(cluster):
                        continue
                    norm = cluster.replace("\ufe0f", "")
                    if norm:
                        add(f"unicode:{norm}", cluster)

        return targets

    @classmethod
    async def resolve(cls, ctx: commands.Context, emotes_text: str) -> list[tuple[str, str]]:
        clean_text = emotes_text.strip()
        if clean_text:
            return cls.extract_targets(clean_text)

        if ctx.message.reference and ctx.message.reference.message_id:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                ref_contents, _, _, _ = MessagePayloadExtractor.extract(ref_msg)
                if ref_contents:
                    return cls.extract_targets(" ".join(ref_contents), allow_plain_names=False)
            except Exception:
                pass
        return []


class StickerParser:
    """Trích xuất sticker từ tin nhắn lệnh, tin nhắn reply hoặc ID/tên."""

    @staticmethod
    async def resolve(ctx: commands.Context, arg: str) -> list[tuple[str, str]]:
        targets: list[tuple[str, str]] = []
        if ctx.message.stickers:
            for s in ctx.message.stickers:
                targets.append((f"id:{s.id}", f"{s.name} (ID: {s.id})"))
            return targets

        clean_arg = arg.strip()
        if not clean_arg and ctx.message.reference and ctx.message.reference.message_id:
            try:
                ref_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                _, ref_stickers, _, _ = MessagePayloadExtractor.extract(ref_msg)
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


class GifParser:
    """Chuẩn hóa URL GIF (Tenor, Giphy, Discord CDN) và file .gif đính kèm."""

    @staticmethod
    def normalize_url(raw_url: str) -> str:
        clean = raw_url.strip().strip("<>").rstrip(".,!?)")
        base = clean.split("?", 1)[0].split("#", 1)[0]
        if "://media.discordapp.net/" in base.lower():
            base = re.sub(r'://media\.discordapp\.net/', '://cdn.discordapp.com/', base, flags=re.IGNORECASE)
        return base

    @classmethod
    def parse_url(cls, raw_url: str) -> tuple[str, str] | None:
        norm = cls.normalize_url(raw_url)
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

    @staticmethod
    def is_gif_attachment(att) -> bool:
        fname = (getattr(att, "filename", "") or "").lower()
        ctype = (getattr(att, "content_type", "") or "").lower()
        return fname.endswith(".gif") or "gif" in ctype

    @classmethod
    async def resolve(cls, ctx: commands.Context, arg: str) -> list[tuple[str, str]]:
        targets: list[tuple[str, str]] = []
        seen_vals: set[str] = set()

        def add_target(val: str, label: str) -> None:
            if val not in seen_vals:
                seen_vals.add(val)
                targets.append((val, label))

        def add_attachment(att) -> None:
            if not cls.is_gif_attachment(att):
                return
            fname = (att.filename or "gif").lower()
            size = att.size or 0
            if size and fname:
                add_target(f"file:{size}:{fname}", f"{att.filename} ({size}B)")
            elif att.url:
                parsed = cls.parse_url(att.url)
                if parsed:
                    add_target(*parsed)

        for att in getattr(ctx.message, "attachments", []) or []:
            add_attachment(att)

        clean_arg = arg.strip()
        if clean_arg:
            for u in URL_RE.findall(clean_arg):
                parsed = cls.parse_url(u)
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
                ref_contents, _, ref_atts, ref_embeds = MessagePayloadExtractor.extract(ref_msg)
                for att in ref_atts:
                    add_attachment(att)

                found_from_text = False
                for text in ref_contents:
                    for u in URL_RE.findall(text):
                        parsed = cls.parse_url(u)
                        if parsed:
                            add_target(*parsed)
                            found_from_text = True

                if not found_from_text:
                    for emb in ref_embeds:
                        for emb_url in MessagePayloadExtractor.iter_embed_urls(emb):
                            parsed = cls.parse_url(emb_url)
                            if parsed:
                                add_target(*parsed)
                                break
            except Exception:
                pass

        return targets
