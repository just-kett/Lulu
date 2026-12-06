import asyncio
from discord import app_commands
from discord.ext import commands

from data import db
from moderation import EmoteParser, GifParser, StickerParser, build_banlist_embeds
from moderation.parsers import format_batch_reply


class ModerationFiltersMixin:
    """Nhóm lệnh quản lý danh sách từ, emote, sticker và GIF bị cấm."""

    async def _add_banned_targets(
        self,
        ctx: commands.Context,
        item_type: str,
        type_label: str,
        targets: list[tuple[str, str]],
        quote_labels: bool = True,
    ) -> None:
        added_labels = []
        existed_labels = []
        for val, label in targets:
            added = await asyncio.to_thread(
                db.add_banned_item,
                str(ctx.guild.id),
                item_type,
                val,
                label,
                str(ctx.author.id),
            )
            display = f"`{label}`" if quote_labels else label
            if added:
                added_labels.append(display)
            else:
                existed_labels.append(display)

        self.engine.invalidate_cache(ctx.guild.id)
        parts = []
        if added_labels:
            parts.append(f"Đã thêm {len(added_labels)} {type_label} cấm: " + ", ".join(added_labels))
        if existed_labels:
            parts.append("Đã có sẵn trong danh sách: " + ", ".join(existed_labels))
        await ctx.reply(format_batch_reply(parts) if parts else f"Không nhận diện được {type_label} hợp lệ.")

    async def _remove_banned_targets(
        self,
        ctx: commands.Context,
        item_type: str,
        type_label: str,
        targets: list[tuple[str, str]],
        quote_labels: bool = True,
    ) -> None:
        current_items = await asyncio.to_thread(db.list_banned_items, str(ctx.guild.id), item_type)
        removed_labels = []
        not_found = []

        for val, label in targets:
            removed = await asyncio.to_thread(db.remove_banned_item, str(ctx.guild.id), item_type, val)
            if not removed:
                search_key = val.split(":", 1)[-1].lower()
                for item in current_items:
                    if search_key in item["display_label"].lower() or search_key in item["item_value"].lower():
                        removed = await asyncio.to_thread(
                            db.remove_banned_item, str(ctx.guild.id), item_type, item["item_value"]
                        )
                        if removed:
                            label = item["display_label"]
                            break
            display = f"`{label}`" if quote_labels else label
            if removed:
                removed_labels.append(display)
            else:
                not_found.append(display)

        self.engine.invalidate_cache(ctx.guild.id)
        parts = []
        if removed_labels:
            parts.append(f"Đã gỡ {len(removed_labels)} {type_label} cấm: " + ", ".join(removed_labels))
        if not_found:
            parts.append("Không tìm thấy trong danh sách: " + ", ".join(not_found))
        await ctx.reply(format_batch_reply(parts) if parts else f"Không nhận diện được {type_label} hợp lệ.")

    @commands.hybrid_command(name='banword')
    @app_commands.describe(word="Từ hoặc cụm từ muốn thêm vào danh sách cấm")
    async def ban_word(self, ctx: commands.Context, *, word: str = ""):
        """Thêm từ hoặc cụm từ vào danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        clean_word = word.strip()
        if not clean_word:
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập từ cần cấm, ví dụ: `!banword từ_xấu`")
            return
        await self.maybe_defer(ctx)
        added = await asyncio.to_thread(
            db.add_banned_item, str(ctx.guild.id), "word", clean_word.lower(), clean_word, str(ctx.author.id)
        )
        self.engine.invalidate_cache(ctx.guild.id)
        if added:
            await ctx.reply(f"Dạ, em đã thêm từ `{clean_word}` vào danh sách cấm của máy chủ rồi ạ!")
        else:
            await ctx.reply(f"Từ `{clean_word}` đã có sẵn trong danh sách cấm từ trước rồi ạ.")

    @commands.hybrid_command(name='unbanword')
    @app_commands.describe(word="Từ hoặc cụm từ muốn gỡ khỏi danh sách cấm")
    async def unban_word(self, ctx: commands.Context, *, word: str = ""):
        """Gỡ từ hoặc cụm từ khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        clean_word = word.strip()
        if not clean_word:
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập từ cần gỡ, ví dụ: `!unbanword từ_xấu`")
            return
        await self.maybe_defer(ctx)
        removed = await asyncio.to_thread(db.remove_banned_item, str(ctx.guild.id), "word", clean_word.lower())
        self.engine.invalidate_cache(ctx.guild.id)
        if removed:
            await ctx.reply(f"Dạ, em đã gỡ `{clean_word}` khỏi danh sách từ cấm rồi ạ.")
        else:
            await ctx.reply(f"Không tìm thấy từ `{clean_word}` trong danh sách từ cấm.")

    @commands.hybrid_command(name='banemote')
    @app_commands.describe(emotes_text="Một hoặc nhiều emote/ID emote cần cấm")
    async def ban_emote(self, ctx: commands.Context, *, emotes_text: str = ""):
        """Thêm một hoặc nhiều emote vào danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        targets = await EmoteParser.resolve(ctx, emotes_text)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy gửi kèm một hoặc nhiều emote muốn cấm, ví dụ: `!banemote <emote1> <emote2>` (hoặc reply tin nhắn chứa emote).")
            return
        await self.maybe_defer(ctx)
        await self._add_banned_targets(ctx, "emote", "emote", targets, quote_labels=False)

    @commands.hybrid_command(name='unbanemote')
    @app_commands.describe(emotes_text="Một hoặc nhiều emote/ID emote cần gỡ cấm")
    async def unban_emote(self, ctx: commands.Context, *, emotes_text: str = ""):
        """Gỡ một hoặc nhiều emote khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        targets = await EmoteParser.resolve(ctx, emotes_text)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy nhập một hoặc nhiều emote/ID emote cần gỡ, ví dụ: `!unbanemote <emote1> <emote2>`")
            return
        await self.maybe_defer(ctx)
        await self._remove_banned_targets(ctx, "emote", "emote", targets, quote_labels=False)

    @commands.hybrid_command(name='bansticker')
    @app_commands.describe(arg="ID hoặc tên sticker cần cấm (hoặc reply sticker)")
    async def ban_sticker(self, ctx: commands.Context, *, arg: str = ""):
        """Cấm sticker (reply tin nhắn chứa sticker hoặc nhập ID/tên)."""
        if not await self._require_admin(ctx):
            return
        targets = await StickerParser.resolve(ctx, arg)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy **reply** vào tin nhắn có sticker rồi gõ `!bansticker`, hoặc nhập tên/ID sticker.")
            return
        await self.maybe_defer(ctx)
        await self._add_banned_targets(ctx, "sticker", "sticker", targets)

    @commands.hybrid_command(name='unbansticker')
    @app_commands.describe(arg="ID hoặc tên sticker cần gỡ cấm")
    async def unban_sticker(self, ctx: commands.Context, *, arg: str = ""):
        """Gỡ sticker khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        targets = await StickerParser.resolve(ctx, arg)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy **reply** tin nhắn có sticker hoặc nhập ID/tên sticker cần gỡ.")
            return
        await self.maybe_defer(ctx)
        await self._remove_banned_targets(ctx, "sticker", "sticker", targets)

    @commands.hybrid_command(name='bangif')
    @app_commands.describe(arg="Link Tenor/Giphy, tên file GIF (hoặc reply tin nhắn chứa GIF)")
    async def ban_gif(self, ctx: commands.Context, *, arg: str = ""):
        """Cấm một hoặc nhiều GIF cùng lúc (reply, file .gif đính kèm hoặc link Tenor/Giphy)."""
        if not await self._require_admin(ctx):
            return
        targets = await GifParser.resolve(ctx, arg)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy **reply** vào tin nhắn chứa GIF rồi gõ `!bangif`, gửi kèm file `.gif`, hoặc dán nhiều link GIF.")
            return
        await self.maybe_defer(ctx)
        await self._add_banned_targets(ctx, "gif", "GIF", targets)

    @commands.hybrid_command(name='unbangif')
    @app_commands.describe(arg="Link hoặc tên GIF cần gỡ cấm")
    async def unban_gif(self, ctx: commands.Context, *, arg: str = ""):
        """Gỡ một hoặc nhiều GIF khỏi danh sách cấm."""
        if not await self._require_admin(ctx):
            return
        targets = await GifParser.resolve(ctx, arg)
        if not targets:
            await self.reply_ephemeral(ctx, "Chỉ huy hãy **reply** vào GIF hoặc nhập một/nhiều link/tên GIF cần gỡ.")
            return
        await self.maybe_defer(ctx)
        await self._remove_banned_targets(ctx, "gif", "GIF", targets)

    @commands.hybrid_command(name='banlist')
    async def list_banned(self, ctx: commands.Context):
        """Hiển thị toàn bộ danh sách từ, emote, sticker, GIF đang bị cấm trong server."""
        if not await self._require_admin(ctx):
            return
        await self.maybe_defer(ctx)

        items, mod_cfg = await asyncio.gather(
            asyncio.to_thread(db.list_banned_items, str(ctx.guild.id)),
            asyncio.to_thread(db.get_guild_mod_settings, str(ctx.guild.id)),
        )
        embeds_to_send = build_banlist_embeds(ctx.guild.name, items, mod_cfg)
        for idx, eb in enumerate(embeds_to_send):
            if idx == 0:
                await ctx.reply(embed=eb)
            else:
                await ctx.send(embed=eb)
