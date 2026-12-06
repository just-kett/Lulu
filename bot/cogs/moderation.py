import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from cogs.base import BaseCog
from data import db
from moderation import (
    EmoteParser,
    GifParser,
    ModerationEngine,
    StickerParser,
    WordFilter,
)
from moderation.parsers import add_chunked_fields, format_batch_reply

_compile_word_pattern = WordFilter.compile_pattern
_extract_emote_targets = EmoteParser.extract_targets
_format_batch_reply = format_batch_reply
_parse_gif_url = GifParser.parse_url


class Moderation(BaseCog):
    """Cog quản trị máy chủ: lọc từ/emote/sticker/GIF cấm, cảnh cáo, mute và ban."""

    def __init__(self, bot: commands.Bot):
        super().__init__(bot)
        self.engine = ModerationEngine(bot)

    @property
    def _filter_cache(self) -> dict[int, dict]:
        return self.engine.filter_cache

    async def cog_load(self):
        await asyncio.to_thread(db.init_db)

    async def check_message_violation(self, message: discord.Message) -> str | None:
        return await self.engine.evaluate_message(message)

    async def find_violation(self, message: discord.Message) -> str | None:
        return await self.engine.find_violation(message)

    async def _check_spam_burst(self, message: discord.Message) -> str | None:
        return await self.engine.check_spam_burst(message)

    async def _handle_violation(self, message: discord.Message, reason: str) -> None:
        await self.engine.handle_violation(message, reason)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or self.is_exempt(message.author):
            return

        reason = await self.engine.evaluate_message(message)
        if reason:
            await self.engine.handle_violation(message, reason)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if not after.guild or self.is_exempt(after.author):
            return
        if before.content == after.content and before.stickers == after.stickers:
            return

        reason = await self.engine.find_violation(after)
        if reason:
            await self.engine.handle_violation(after, reason)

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

        if self.is_exempt(member):
            return

        reason = await self.engine.find_reaction_violation(guild.id, payload.emoji)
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
            await self.engine.record_warn_and_punish(
                guild,
                channel,
                member,
                reason,
                warn_message=f"Chỉ huy {member.mention}, đừng có dùng mấy cái emoji biến thái đó để react tin nhắn nữa!",
            )

    async def _require_admin(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            await self.reply_ephemeral(ctx, "Lệnh quản trị chỉ hoạt động bên trong máy chủ thôi ạ.")
            return False
        if not self.is_admin(ctx.author):
            await self.reply_ephemeral(ctx, "Dạ, chỉ có Chỉ huy Kett hoặc Quản trị viên mới có quyền dùng lệnh quản trị này thôi ạ.")
            return False
        return True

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
        spam_str = f"{mod_cfg['spam_limit']} tin/{mod_cfg['spam_window']}s" if mod_cfg["spam_limit"] > 0 else "Tắt"
        invite_str = "Bật" if mod_cfg["block_invites"] else "Tắt"
        log_cid = mod_cfg.get("mod_log_channel_id") or ""
        log_str = f"<#{log_cid}>" if log_cid.isdigit() else "Tắt"

        words = [f"`{i['display_label']}`" for i in items if i["item_type"] == "word"]
        emotes = [i["display_label"] for i in items if i["item_type"] == "emote"]
        stickers = [f"`{i['display_label']}`" for i in items if i["item_type"] == "sticker"]
        gifs = [f"`{i['display_label']}`" for i in items if i["item_type"] == "gif"]

        embed = discord.Embed(
            title=f"Danh sách kiểm duyệt — {ctx.guild.name}",
            description=(
                f"Ngưỡng: **{mod_cfg['max_warnings']} lần** → Mute **{mod_cfg['mute_minutes']} phút** | "
                f"Anti-spam: **{spam_str}** | Chặn link mời: **{invite_str}** | Mod Log: {log_str}"
            ),
            color=discord.Color.blue(),
        )
        add_chunked_fields(embed, "Từ bị cấm", words)
        add_chunked_fields(embed, "Emote bị cấm", emotes)
        add_chunked_fields(embed, "Sticker bị cấm", stickers)
        add_chunked_fields(embed, "GIF bị cấm", gifs)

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
    @app_commands.describe(member="Thành viên bị cảnh cáo", reason="Lý do cảnh cáo")
    async def warn_member(self, ctx: commands.Context, member: discord.Member, *, reason: str = "Vi phạm nội quy máy chủ"):
        """Gửi cảnh cáo thủ công tới thành viên và tự động mute nếu đạt ngưỡng."""
        if not await self._require_admin(ctx):
            return
        if member.id == ctx.author.id:
            await self.reply_ephemeral(ctx, "Chỉ huy không thể tự cảnh cáo chính mình được đâu ạ.")
            return
        if self.is_exempt(member):
            await self.reply_ephemeral(ctx, "Không thể cảnh cáo Bot, Chỉ huy Kett hoặc Quản trị viên ạ.")
            return
        await self.maybe_defer(ctx)
        await self.engine.record_warn_and_punish(ctx.guild, ctx.channel, member, reason)
        if isinstance(getattr(ctx, "interaction", None), discord.Interaction):
            await ctx.reply(f"Đã ghi nhận cảnh cáo cho **{member.display_name}**.", ephemeral=True)

    @commands.hybrid_command(name='warns')
    @app_commands.describe(member="Thành viên cần xem hồ sơ cảnh cáo (để trống để xem của bạn)")
    async def view_warnings(self, ctx: commands.Context, member: discord.Member | None = None):
        """Xem số lần và lịch sử cảnh cáo của bản thân hoặc thành viên."""
        if not ctx.guild:
            return
        target = member or ctx.author
        if target.id != ctx.author.id and not self.is_admin(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy hoặc Quản trị viên mới xem được cảnh cáo của người khác ạ.")
            return
        await self.maybe_defer(ctx)

        gid = str(ctx.guild.id)
        warnings_list, mod_cfg = await asyncio.gather(
            asyncio.to_thread(db.get_active_warnings, gid, str(target.id)),
            asyncio.to_thread(db.get_guild_mod_settings, gid),
        )
        max_warn = mod_cfg["max_warnings"]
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
    @app_commands.describe(member="Thành viên cần xóa cảnh cáo")
    async def clear_warnings(self, ctx: commands.Context, member: discord.Member):
        """Xóa toàn bộ cảnh cáo đang hiệu lực cho một thành viên."""
        if not await self._require_admin(ctx):
            return
        await self.maybe_defer(ctx)
        cleared = await asyncio.to_thread(db.clear_active_warnings, str(ctx.guild.id), str(member.id))
        await ctx.reply(f"Dạ, em đã xóa **{cleared}** cảnh cáo cho **{member.display_name}** rồi ạ.")

    @commands.hybrid_command(name='maxwarn')
    @app_commands.describe(count="Số lần cảnh cáo tối đa trước khi tự động Mute (1-20, để trống để xem)")
    async def set_max_warn(self, ctx: commands.Context, count: commands.Range[int, 1, 20] | None = None):
        """Xem hoặc thay đổi ngưỡng cảnh cáo tối đa trước khi tự động Mute."""
        if not await self._require_admin(ctx):
            return
        await self.maybe_defer(ctx)
        gid = str(ctx.guild.id)
        if count is None:
            curr = await asyncio.to_thread(db.get_guild_max_warnings, gid)
            await ctx.reply(f"Ngưỡng cảnh cáo tự động Mute hiện tại là **{curr} lần**.")
            return
        await asyncio.to_thread(db.set_guild_max_warnings, gid, count)
        self.engine.invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã cập nhật ngưỡng cảnh cáo tự động Mute thành **{count} lần** rồi ạ!")

    @commands.hybrid_command(name='mutetime')
    @app_commands.describe(minutes="Số phút tự động Mute khi vượt ngưỡng (1-40320, để trống để xem)")
    async def set_mute_time(self, ctx: commands.Context, minutes: commands.Range[int, 1, 40320] | None = None):
        """Xem hoặc thay đổi thời gian Mute (phút) khi vượt ngưỡng cảnh cáo."""
        if not await self._require_admin(ctx):
            return
        await self.maybe_defer(ctx)
        gid = str(ctx.guild.id)
        if minutes is None:
            curr = await asyncio.to_thread(db.get_guild_mute_minutes, gid)
            await ctx.reply(f"Thời gian tự động Mute hiện tại là **{curr} phút**.")
            return
        await asyncio.to_thread(db.set_guild_mute_minutes, gid, minutes)
        self.engine.invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã cập nhật thời gian tự động Mute thành **{minutes} phút** rồi ạ!")

    @commands.hybrid_command(name='mute')
    @app_commands.describe(member="Thành viên cần Mute", minutes="Số phút Mute (1-40320)", reason="Lý do Mute")
    async def mute_member(self, ctx: commands.Context, member: discord.Member, minutes: commands.Range[int, 1, 40320] | None = None, *, reason: str = "Vi phạm quy định máy chủ"):
        """Mute (timeout) trực tiếp một thành viên trong số phút chỉ định."""
        if not await self._require_admin(ctx):
            return
        if member.id == ctx.author.id or self.is_exempt(member):
            await self.reply_ephemeral(ctx, "Không thể mute Chỉ huy Kett, Quản trị viên hoặc Bot ạ.")
            return
        await self.maybe_defer(ctx)
        mute_minutes = minutes if minutes is not None else await asyncio.to_thread(db.get_guild_mute_minutes, str(ctx.guild.id))
        muted, mute_err = await self.engine.mute_member(ctx.guild, member, mute_minutes, f"Bởi {ctx.author}: {reason}")
        if muted:
            msg_text = f"Em đã khóa mõm chỉ huy {member.mention} trong {mute_minutes} phút"
            if isinstance(getattr(ctx, "interaction", None), discord.Interaction):
                await ctx.reply(msg_text)
            else:
                await ctx.send(msg_text)
            await self.engine.send_mod_log(
                ctx.guild,
                "Mute thủ công",
                [
                    ("Thành viên", f"{member.mention} (`{member.id}`)"),
                    ("Thực hiện bởi", f"{ctx.author.mention} (`{ctx.author.id}`)"),
                    ("Thời lượng", f"{mute_minutes} phút"),
                    ("Lý do", reason),
                ],
                color=discord.Color.red(),
            )
        else:
            await self.reply_ephemeral(ctx, f"Không thể mute **{member.display_name}**: {mute_err}")

    @commands.hybrid_command(name='unmute')
    @app_commands.describe(member="Thành viên cần gỡ Mute")
    async def unmute_member(self, ctx: commands.Context, member: discord.Member):
        """Gỡ Mute (timeout) cho một thành viên."""
        if not await self._require_admin(ctx):
            return
        await self.maybe_defer(ctx)
        try:
            await member.timeout(None, reason=f"Gỡ mute bởi {ctx.author}")
            await ctx.reply(f"Đã gỡ mute cho **{member.display_name}** rồi ạ.")
            await self.engine.send_mod_log(
                ctx.guild,
                "Gỡ Mute",
                [
                    ("Thành viên", f"{member.mention} (`{member.id}`)"),
                    ("Thực hiện bởi", f"{ctx.author.mention} (`{ctx.author.id}`)"),
                ],
                color=discord.Color.green(),
            )
        except discord.Forbidden:
            await self.reply_ephemeral(ctx, "LuLu thiếu quyền **Moderate Members** hoặc vai trò của thành viên này cao hơn LuLu.")
        except discord.HTTPException as e:
            await self.reply_ephemeral(ctx, f"Lỗi Discord API khi gỡ mute: {e}")

    @commands.hybrid_command(name='ban')
    @app_commands.describe(member="Thành viên cần Ban khỏi máy chủ", reason="Lý do Ban")
    async def ban_member(self, ctx: commands.Context, member: discord.Member, *, reason: str = "Vi phạm quy định máy chủ"):
        """Ban trực tiếp một thành viên khỏi máy chủ."""
        if not await self._require_admin(ctx):
            return
        if member.id == ctx.author.id:
            await self.reply_ephemeral(ctx, "Chỉ huy không thể tự ban chính mình được đâu ạ.")
            return
        if self.is_commander(member):
            await self.reply_ephemeral(ctx, "Em không bao giờ ban Chỉ huy Kett đâu ạ!")
            return
        if member.id == self.bot.user.id:
            await self.reply_ephemeral(ctx, "Em không thể tự ban chính mình được ạ.")
            return
        await self.maybe_defer(ctx)
        banned, ban_err = await self.engine.ban_member(ctx.guild, member, f"Bởi {ctx.author}: {reason}")
        if banned:
            await asyncio.to_thread(db.clear_active_warnings, str(ctx.guild.id), str(member.id))
            await ctx.reply(f"Đã Ban **{member.display_name}** (`{member.id}`).\n• **Lý do:** {reason}")
            await self.engine.send_mod_log(
                ctx.guild,
                "Ban thành viên",
                [
                    ("Thành viên", f"**{member.display_name}** (`{member.id}`)"),
                    ("Thực hiện bởi", f"{ctx.author.mention} (`{ctx.author.id}`)"),
                    ("Lý do", reason),
                ],
                color=discord.Color.dark_red(),
            )
        else:
            await self.reply_ephemeral(ctx, f"Không thể Ban **{member.display_name}**: {ban_err}")

    @commands.hybrid_command(name='unban')
    @app_commands.describe(user_id="Discord User ID cần gỡ Ban")
    async def unban_member(self, ctx: commands.Context, user_id: str = ""):
        """Gỡ Ban cho thành viên theo User ID."""
        if not await self._require_admin(ctx):
            return
        clean_id = user_id.strip().strip("<@!>")
        if not clean_id.isdigit():
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập đúng User ID cần gỡ ban, ví dụ: `!unban 123456789012345678`")
            return
        await self.maybe_defer(ctx)
        try:
            user = discord.Object(id=int(clean_id))
            await ctx.guild.unban(user, reason=f"Gỡ ban bởi {ctx.author}")
            await ctx.reply(f"Đã gỡ Ban cho người dùng ID `{clean_id}` rồi ạ.")
            await self.engine.send_mod_log(
                ctx.guild,
                "Gỡ Ban",
                [
                    ("User ID", f"`{clean_id}`"),
                    ("Thực hiện bởi", f"{ctx.author.mention} (`{ctx.author.id}`)"),
                ],
                color=discord.Color.green(),
            )
        except discord.NotFound:
            await self.reply_ephemeral(ctx, f"Không tìm thấy người dùng ID `{clean_id}` trong danh sách bị Ban.")
        except discord.Forbidden:
            await self.reply_ephemeral(ctx, "LuLu thiếu quyền **Ban Members** để gỡ Ban.")
        except discord.HTTPException as e:
            await self.reply_ephemeral(ctx, f"Lỗi Discord API khi gỡ ban: {e}")

    @commands.hybrid_command(name='purge')
    @app_commands.describe(amount="Số lượng tin nhắn gần nhất cần xóa (1-100)")
    async def purge_messages(self, ctx: commands.Context, amount: commands.Range[int, 1, 100] | None = None):
        """Xóa nhanh N tin nhắn gần nhất trong kênh (từ 1 đến 100)."""
        if not await self._require_admin(ctx):
            return
        if amount is None:
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập số lượng tin nhắn cần xóa từ `1` đến `100` (VD: `!purge 10`).")
            return
        await self.maybe_defer(ctx, ephemeral=True)
        try:
            is_slash = isinstance(getattr(ctx, "interaction", None), discord.Interaction)
            purge_limit = amount if is_slash else amount + 1
            deleted = await ctx.channel.purge(limit=purge_limit)
            actual_deleted = len(deleted) if is_slash else max(0, len(deleted) - 1)
            if is_slash:
                await ctx.reply(f"Đã dọn dẹp **{actual_deleted}** tin nhắn theo lệnh của {ctx.author.mention}.", ephemeral=True)
            else:
                msg = await ctx.send(f"Đã dọn dẹp **{actual_deleted}** tin nhắn theo lệnh của {ctx.author.mention}.")
                await asyncio.sleep(4)
                await msg.delete()
            await self.engine.send_mod_log(
                ctx.guild,
                "Dọn dẹp tin nhắn (Purge)",
                [
                    ("Kênh", getattr(ctx.channel, "mention", str(ctx.channel.id))),
                    ("Thực hiện bởi", f"{ctx.author.mention} (`{ctx.author.id}`)"),
                    ("Số lượng đã xóa", f"{actual_deleted} tin nhắn"),
                ],
                color=discord.Color.blue(),
            )
        except discord.Forbidden:
            await self.reply_ephemeral(ctx, "LuLu thiếu quyền **Manage Messages** để xóa tin nhắn trong kênh này.")
        except discord.HTTPException as e:
            await self.reply_ephemeral(ctx, f"Không thể xóa tin nhắn: {e}")

    @commands.hybrid_command(name='antispam')
    @app_commands.describe(count="Số tin nhắn (2-50), hoặc 'off' để tắt (để trống để xem)", window="Khung thời gian tính bằng giây (1-60)")
    async def set_antispam(self, ctx: commands.Context, count: str = "", window: commands.Range[int, 1, 60] = 5):
        """Xem hoặc cấu hình chống spam tin nhắn liên tiếp (VD: !antispam 6 5 hoặc !antispam off)."""
        if not await self._require_admin(ctx):
            return
        gid = str(ctx.guild.id)
        clean = count.strip().lower()
        if not clean:
            await self.maybe_defer(ctx)
            cfg = await asyncio.to_thread(db.get_guild_mod_settings, gid)
            if cfg["spam_limit"] <= 0:
                await ctx.reply("Chống spam hiện đang **tắt**.")
            else:
                await ctx.reply(
                    f"Chống spam hiện tại: cảnh cáo nếu gửi từ **{cfg['spam_limit']} tin** trong **{cfg['spam_window']} giây**."
                )
            return
        if clean in ("off", "tat", "0", "disable"):
            await self.maybe_defer(ctx)
            await asyncio.to_thread(db.set_guild_antispam, gid, 0, 5)
            self.engine.invalidate_cache(ctx.guild.id)
            await ctx.reply("Dạ, em đã **tắt** tính năng chống spam tin nhắn liên tiếp rồi ạ.")
            return
        if not clean.isdigit() or int(clean) < 2 or int(clean) > 50:
            await self.reply_ephemeral(ctx, "Cú pháp hợp lệ: `!antispam <số_tin 2-50> [giây 1-60]` hoặc `!antispam off`.")
            return
        await self.maybe_defer(ctx)
        limit_val = int(clean)
        await asyncio.to_thread(db.set_guild_antispam, gid, limit_val, window)
        self.engine.invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã bật chống spam: **{limit_val} tin** trong **{window} giây**.")

    @commands.hybrid_command(name='blockinvites')
    @app_commands.describe(mode="Chọn bật (on) hoặc tắt (off), để trống để xem")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Bật (on)", value="on"),
            app_commands.Choice(name="Tắt (off)", value="off"),
        ]
    )
    async def set_block_invites(self, ctx: commands.Context, mode: str = ""):
        """Xem hoặc bật/tắt tự động chặn link mời Discord (on/off)."""
        if not await self._require_admin(ctx):
            return
        gid = str(ctx.guild.id)
        clean = mode.strip().lower()
        if not clean:
            await self.maybe_defer(ctx)
            cfg = await asyncio.to_thread(db.get_guild_mod_settings, gid)
            state = "bật" if cfg["block_invites"] else "tắt"
            await ctx.reply(f"Chế độ tự động chặn link mời Discord hiện đang **{state}**.")
            return
        if clean in ("on", "bat", "true", "enable"):
            enabled = True
        elif clean in ("off", "tat", "false", "disable"):
            enabled = False
        else:
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập `on` hoặc `off` (VD: `!blockinvites on`).")
            return
        await self.maybe_defer(ctx)
        await asyncio.to_thread(db.set_guild_block_invites, gid, enabled)
        self.engine.invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em đã **{'bật' if enabled else 'tắt'}** tự động chặn link mời Discord rồi ạ.")

    @commands.hybrid_command(name='modlog')
    @app_commands.describe(target="Tag kênh (#kênh), nhập ID kênh để nhận log kiểm duyệt, hoặc 'off' để tắt")
    async def set_mod_log(self, ctx: commands.Context, target: str = ""):
        """Xem, cài đặt hoặc tắt kênh ghi nhật ký kiểm duyệt."""
        if not await self._require_admin(ctx):
            return
        gid = str(ctx.guild.id)
        clean = target.strip()
        if not clean:
            await self.maybe_defer(ctx)
            cfg = await asyncio.to_thread(db.get_guild_mod_settings, gid)
            cid = cfg.get("mod_log_channel_id") or ""
            if cid.isdigit():
                await ctx.reply(f"Kênh nhật ký kiểm duyệt hiện tại: <#{cid}>.")
            else:
                await ctx.reply("Kênh nhật ký kiểm duyệt hiện đang **tắt**. Dùng `!modlog #kênh` để bật ạ.")
            return
        if clean.lower() in ("off", "tat", "0", "disable"):
            await self.maybe_defer(ctx)
            await asyncio.to_thread(db.set_guild_mod_log_channel, gid, "")
            self.engine.invalidate_cache(ctx.guild.id)
            await ctx.reply("Dạ, em đã **tắt** kênh nhật ký kiểm duyệt rồi ạ.")
            return

        cid = clean.strip("<#>")
        if not cid.isdigit():
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng tag kênh (VD: `!modlog #mod-log`) hoặc nhập `off` để tắt ạ.")
            return
        channel_obj = ctx.guild.get_channel(int(cid))
        if channel_obj is None or not hasattr(channel_obj, "send"):
            await self.reply_ephemeral(ctx, "Không tìm thấy kênh văn bản hợp lệ trong máy chủ này ạ.")
            return
        await self.maybe_defer(ctx)
        await asyncio.to_thread(db.set_guild_mod_log_channel, gid, cid)
        self.engine.invalidate_cache(ctx.guild.id)
        await ctx.reply(f"Dạ, em sẽ gửi nhật ký kiểm duyệt vào kênh {channel_obj.mention} rồi ạ!")

    @commands.hybrid_command(name='modhelp')
    async def mod_help(self, ctx: commands.Context):
        """Hiển thị hướng dẫn đầy đủ các lệnh quản trị, trí nhớ và AI của LuLu."""
        embed = discord.Embed(
            title="Bảng lệnh Quản trị & Trí nhớ LuLu",
            description="Tự động kiểm duyệt nội dung, cảnh cáo/Mute khi vượt ngưỡng và quản lý trí nhớ AI.",
            color=discord.Color.teal(),
        )
        if self.bot.user:
            embed.set_author(name=self.bot.user.display_name, icon_url=self.bot.user.display_avatar.url)

        embed.add_field(
            name="Bộ lọc nội dung cấm",
            value=(
                "`!banword` / `!unbanword <từ>` — Thêm, gỡ từ cấm\n"
                "`!banemote` / `!unbanemote [emote/reply]` — Thêm, gỡ nhiều emote cấm\n"
                "`!bansticker` / `!unbansticker [ID/tên/reply]` — Thêm, gỡ sticker cấm\n"
                "`!bangif` / `!unbangif [link/file/reply]` — Thêm, gỡ GIF cấm\n"
                "`!banlist` — Xem toàn bộ danh sách cấm và cấu hình"
            ),
            inline=False,
        )
        embed.add_field(
            name="Cảnh cáo & Tự động bảo vệ",
            value=(
                "`!warn @user [lý do]` — Cảnh cáo\n"
                "`!warns [@user]` — Xem cảnh cáo\n"
                "`!clearwarn @user` — Xóa cảnh cáo\n"
                "`!maxwarn [1-20]` — Ngưỡng tự Mute\n"
                "`!mutetime [1-40320]` — Thời gian Mute (phút)\n"
                "`!antispam [2-50] [1-60s] | off` — Chống spam\n"
                "`!blockinvites [on/off]` — Chặn link mời\n"
                "`!modlog [#kênh | off]` — Kênh nhật ký"
            ),
            inline=True,
        )
        embed.add_field(
            name="Xử lý thành viên & Kênh",
            value=(
                "`!mute @user [phút] [lý do]` — Mute\n"
                "`!unmute @user` — Gỡ Mute\n"
                "`!ban @user [lý do]` — Ban\n"
                "`!unban <ID>` — Gỡ Ban\n"
                "`!purge <1-100>` — Xóa tin nhắn\n"
                "`!modhelp` — Hiển thị bảng lệnh"
            ),
            inline=True,
        )
        embed.add_field(
            name="Rule cho thành viên",
            value=(
                "`!memo [view] [@user]` — Xem hồ sơ ghi nhớ\n"
                "`!memo add @user <nội dung>` | `del @user <số>` | `set @user <nội dung>` — Sửa ghi nhớ\n"
                "`!persona [list]` | `set <@user|ID> <quy tắc>` | `del <@user|ID>` — Quy tắc ứng xử theo User ID\n"
                "`!clear [@user | ID | all]` — Xóa lịch sử & ghi nhớ"
            ),
            inline=False,
        )
        embed.set_footer(text="Hỗ trợ cả !lệnh và /lệnh")
        await ctx.reply(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
