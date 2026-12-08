from dataclasses import dataclass
from typing import Protocol

from moderation.parsers import (
    CUSTOM_EMOTE_RE,
    INVITE_RE,
    URL_RE,
    ZERO_WIDTH_RE,
    GifParser,
    MessagePayloadExtractor,
    WordFilter,
)


@dataclass(slots=True)
class MessagePayload:
    """Dữ liệu văn bản và media đã trích xuất từ một tin nhắn Discord để chạy rule kiểm duyệt."""

    contents: list[str]
    stickers: list
    attachments: list
    embeds: list
    combined_content: str


class ModerationRule(Protocol):
    """Giao diện chuẩn cho một quy tắc kiểm duyệt nội dung (Chain of Responsibility)."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None: ...


class StickerRule:
    """Kiểm tra sticker bị cấm theo ID hoặc tên."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        for sticker in payload.stickers:
            if str(sticker.id) in rules["sticker_ids"] or sticker.name.lower() in rules["sticker_names"]:
                return f"Sử dụng sticker bị cấm: `{sticker.name}`"
        return None


class GifRule:
    """Kiểm tra GIF bị cấm từ tệp đính kèm, embed và URL."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        if not (rules["gif_keys"] or rules["gif_names"]):
            return None

        for att in payload.attachments:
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

        for emb in payload.embeds:
            for emb_url in MessagePayloadExtractor.iter_embed_urls(emb):
                parsed = GifParser.parse_url(emb_url)
                if parsed and parsed[0] in rules["gif_keys"]:
                    return f"Gửi GIF bị cấm: {parsed[1]}"

        for text in payload.contents:
            for raw_url in URL_RE.findall(text):
                parsed = GifParser.parse_url(raw_url)
                if parsed and parsed[0] in rules["gif_keys"]:
                    return f"Gửi GIF bị cấm: {parsed[1]}"

        return None


class InviteRule:
    """Chặn link mời Discord trái phép khi máy chủ bật chế độ block_invites."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        if payload.contents and rules.get("block_invites") and INVITE_RE.search(payload.combined_content):
            return "Gửi link mời Discord không được phép"
        return None


class CustomEmoteRule:
    """Kiểm tra custom emote Discord bị cấm theo ID hoặc tên."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        if not payload.contents:
            return None
        for name, emote_id in CUSTOM_EMOTE_RE.findall(payload.combined_content):
            if emote_id in rules["emote_ids"] or name.lower() in rules["emote_names"]:
                return f"Sử dụng emote bị cấm: `:{name}:`"
        return None


class UnicodeEmoteRule:
    """Kiểm tra emoji Unicode bị cấm."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        if not payload.contents:
            return None
        norm_content = payload.combined_content.replace("\ufe0f", "")
        for u_val, u_label in rules["unicode_emotes"]:
            if u_val and u_val in norm_content:
                return f"Sử dụng emote bị cấm: {u_label}"
        return None


class WordRule:
    """Kiểm tra từ ngữ bị cấm kèm chuẩn hóa chống lách ký tự ẩn."""

    def check(self, payload: MessagePayload, rules: dict) -> str | None:
        if not payload.contents:
            return None
        text_only = ZERO_WIDTH_RE.sub("", CUSTOM_EMOTE_RE.sub(" ", payload.combined_content))
        deobfuscated = WordFilter.deobfuscate(text_only)
        for label, pattern in rules["word_patterns"]:
            if pattern.search(text_only) or pattern.search(deobfuscated):
                return f"Sử dụng từ ngữ bị cấm: `{label}`"
        return None


DEFAULT_MESSAGE_RULES: tuple[ModerationRule, ...] = (
    StickerRule(),
    GifRule(),
    InviteRule(),
    CustomEmoteRule(),
    UnicodeEmoteRule(),
    WordRule(),
)
