import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from data import db
from moderation import build_mod_help_embed, build_warns_embed


class ModerationActionsMixin:
    """Nhóm lệnh xử lý cảnh cáo, mute/ban, dọn tin nhắn, cấu hình bảo vệ và hướng dẫn."""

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

        await ctx.reply(embed=build_warns_embed(target.display_name, warnings_list, max_warn))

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
    async def mute_member(
        self,
        ctx: commands.Context,
        member: discord.Member,
        minutes: commands.Range[int, 1, 40320] | None = None,
        *,
        reason: str = "Vi phạm quy định máy chủ",
    ):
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
        await ctx.reply(embed=build_mod_help_embed(self.bot.user))
