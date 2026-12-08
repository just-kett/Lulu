from dataclasses import dataclass
import ipaddress
import re
import urllib.parse
import aiohttp
import discord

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


@dataclass(slots=True)
class MediaExtractionResult:
    """Kết quả trích xuất media Vision kèm thống kê ảnh quá khổ hoặc ảnh phụ bị bỏ qua."""

    images: list[tuple[bytes, str]]
    oversize_count: int = 0
    extra_count: int = 0

    def to_meta_dict(self) -> dict[str, int]:
        return {"oversize_count": self.oversize_count, "extra_count": self.extra_count}


class MediaExtractor:
    """Trích xuất an toàn ảnh, GIF và sticker từ tin nhắn Discord kèm bảo vệ SSRF."""

    def __init__(self, bot: discord.Client):
        self.bot = bot
        self._last_fetch_too_large = False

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

    async def fetch_image_from_url(self, url: str) -> tuple[bytes, str] | None:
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

    async def _extract_visual_with_meta(
        self,
        msg: discord.Message | None,
        fetch_fn=None,
    ) -> tuple[tuple[bytes, str] | None, int, int]:
        if msg is None:
            return None, 0, 0

        fetcher = fetch_fn or self.fetch_image_from_url
        fetch_owner = getattr(fetcher, "__self__", self)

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
                    fetched = await fetcher(sticker_url)
                    if fetched:
                        chosen = fetched
                    elif getattr(fetch_owner, "_last_fetch_too_large", False) or self._last_fetch_too_large:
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
            fetched = await fetcher(emb_url)
            if fetched:
                chosen = fetched
            elif getattr(fetch_owner, "_last_fetch_too_large", False) or self._last_fetch_too_large:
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
            fetched = await fetcher(clean_url)
            if fetched:
                chosen = fetched
            elif getattr(fetch_owner, "_last_fetch_too_large", False) or self._last_fetch_too_large:
                oversize_count += 1

        return chosen, oversize_count, extra_count

    async def extract_with_meta(
        self,
        message: discord.Message,
        replied_message: discord.Message | None = None,
        fetch_fn=None,
    ) -> MediaExtractionResult:
        visual, oversize, extra = await self._extract_visual_with_meta(message, fetch_fn=fetch_fn)
        if visual is None and replied_message is not None:
            rep_visual, rep_oversize, rep_extra = await self._extract_visual_with_meta(
                replied_message, fetch_fn=fetch_fn
            )
            visual = rep_visual
            oversize += rep_oversize
            extra += rep_extra
        images = [visual] if visual is not None else []
        return MediaExtractionResult(images=images, oversize_count=oversize, extra_count=extra)

    async def extract_images(
        self,
        message: discord.Message,
        replied_message: discord.Message | None = None,
        fetch_fn=None,
    ) -> list[tuple[bytes, str]]:
        result = await self.extract_with_meta(message, replied_message=replied_message, fetch_fn=fetch_fn)
        return result.images
