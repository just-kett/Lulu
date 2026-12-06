import asyncio
import discord
from discord.ext import commands

from cogs.base import BaseCog
from cogs.moderation_actions import ModerationActionsMixin
from cogs.moderation_filters import ModerationFiltersMixin
from data import db
from moderation import (
    EmoteParser,
    GifParser,
    ModerationEngine,
    WordFilter,
)
from moderation.parsers import format_batch_reply

_compile_word_pattern = WordFilter.compile_pattern
_extract_emote_targets = EmoteParser.extract_targets
_format_batch_reply = format_batch_reply
_parse_gif_url = GifParser.parse_url


class Moderation(ModerationFiltersMixin, ModerationActionsMixin, BaseCog):
    """Cog quản trị máy chủ: lọc nội dung cấm, cảnh cáo, mute, ban và điều phối sự kiện."""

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


async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
