import asyncio
import re
import time
import discord
from discord.ext import commands

from data import db

CLEAR_REJECT_RE = re.compile(
    r'\b(?:không\s+đồng\s+ý|ko\s+đồng\s+ý|k\s+đồng\s+ý|từ\s+chối|không|ko|no|hủy|reject|cancel)\b',
    re.IGNORECASE | re.UNICODE,
)
CLEAR_APPROVE_RE = re.compile(
    r'\b(?:đồng\s+ý|được|duyệt|ok|oke|okay|yes|ừ|ờ|approve)\b',
    re.IGNORECASE | re.UNICODE,
)


class ClearApprovalView(discord.ui.View):
    """Giao diện nút bấm duyệt yêu cầu !clear cho Chỉ huy Kett."""

    def __init__(
        self,
        manager: "ClearApprovalManager",
        session_id: str,
        requester: discord.User | discord.Member,
        is_commander_fn,
        timeout: float = 300.0,
    ):
        super().__init__(timeout=timeout)
        self.manager = manager
        self.session_id = session_id
        self.requester = requester
        self.is_commander_fn = is_commander_fn
        self.message: discord.Message | None = None

    def disable_all_buttons(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    def _pop_state(self) -> None:
        self.manager.pending_clears.pop((self.session_id, self.requester.id), None)
        if self.message is not None:
            self.manager.pending_requests.pop(self.message.id, None)

    @discord.ui.button(label="Đồng ý", style=discord.ButtonStyle.success)
    async def approve_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_commander_fn(interaction.user):
            await interaction.response.send_message(
                "Chỉ có Chỉ huy Kett mới có quyền đồng ý hoặc từ chối yêu cầu này ạ.",
                ephemeral=True,
            )
            return
        self._pop_state()
        self.disable_all_buttons()
        self.stop()
        await asyncio.to_thread(db.clear_history, self.session_id, str(self.requester.id))
        await asyncio.to_thread(db.reset_user_memory, str(self.requester.id))
        await interaction.response.edit_message(
            content=f"Dạ Chỉ huy, toàn bộ tin nhắn và hồ sơ ghi nhớ của {self.requester.mention} đã được xóa sạch khỏi hệ thống rồi ạ!",
            view=self,
        )

    @discord.ui.button(label="Từ chối", style=discord.ButtonStyle.danger)
    async def reject_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_commander_fn(interaction.user):
            await interaction.response.send_message(
                "Chỉ có Chỉ huy Kett mới có quyền đồng ý hoặc từ chối yêu cầu này ạ.",
                ephemeral=True,
            )
            return
        self._pop_state()
        self.disable_all_buttons()
        self.stop()
        await interaction.response.edit_message(
            content=f"Dạ rõ thưa Chỉ huy, em sẽ giữ nguyên tin nhắn và hồ sơ của {self.requester.mention} ạ.",
            view=self,
        )

    async def on_timeout(self) -> None:
        self._pop_state()
        self.disable_all_buttons()
        if self.message is not None and hasattr(self.message, "edit"):
            try:
                await self.message.edit(
                    content=f"Yêu cầu xóa dữ liệu của {self.requester.mention} đã quá hạn xác nhận ạ.",
                    view=self,
                )
            except Exception:
                pass


class ConfirmClearAllView(discord.ui.View):
    """Hộp thoại nút xác nhận cho lệnh nguy hiểm !clear all."""

    def __init__(
        self,
        manager: "ClearApprovalManager",
        is_commander_fn,
        timeout: float = 30.0,
    ):
        super().__init__(timeout=timeout)
        self.manager = manager
        self.is_commander_fn = is_commander_fn
        self.message: discord.Message | None = None

    def disable_all_buttons(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    @discord.ui.button(label="Xác nhận xóa toàn bộ", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_commander_fn(interaction.user):
            await interaction.response.send_message(
                "Chỉ có Chỉ huy Kett mới có quyền thực hiện thao tác này ạ.",
                ephemeral=True,
            )
            return
        self.disable_all_buttons()
        self.stop()
        msg_count, mem_count = await asyncio.to_thread(db.clear_all_memory_and_history)
        self.manager.clear_all_pending()
        await interaction.response.edit_message(
            content=f"Dạ Chỉ huy, em đã xóa sạch toàn bộ dữ liệu trên toàn hệ thống ({msg_count} tin nhắn và {mem_count} hồ sơ ghi nhớ) rồi ạ!",
            view=self,
        )

    @discord.ui.button(label="Hủy", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.is_commander_fn(interaction.user):
            await interaction.response.send_message(
                "Chỉ có Chỉ huy Kett mới có quyền thực hiện thao tác này ạ.",
                ephemeral=True,
            )
            return
        self.disable_all_buttons()
        self.stop()
        await interaction.response.edit_message(
            content="Dạ rõ thưa Chỉ huy, em đã hủy thao tác `!clear all` và giữ nguyên toàn bộ dữ liệu ạ.",
            view=self,
        )

    async def on_timeout(self) -> None:
        self.disable_all_buttons()
        if self.message is not None and hasattr(self.message, "edit"):
            try:
                await self.message.edit(
                    content="Thao tác xác nhận `!clear all` đã quá thời gian chờ nên đã tự động hủy ạ.",
                    view=self,
                )
            except Exception:
                pass


class ClearApprovalManager:
    """Quản lý xác nhận qua nút bấm hoặc reply từ Chỉ huy Kett và cooldown 1 tiếng cho lệnh !clear."""

    def __init__(self, cooldown_seconds: int = 3600, approval_ttl_seconds: int = 300):
        self.cooldown_seconds = cooldown_seconds
        self.approval_ttl_seconds = approval_ttl_seconds
        self.pending_clears: dict[tuple[str, int], float] = {}
        self.pending_requests: dict[int, dict] = {}
        self.cooldowns: dict[int, float] = {}

    def has_pending(self, message_id: int) -> bool:
        return message_id in self.pending_requests

    def clear_all_pending(self) -> None:
        for info in list(self.pending_requests.values()):
            view = info.get("view")
            if view is not None:
                view.disable_all_buttons()
                view.stop()
        self.pending_clears.clear()
        self.pending_requests.clear()

    def _cleanup_expired(self, now: float) -> None:
        expired_ids = [mid for mid, info in self.pending_requests.items() if now > info["expires_at"]]
        for mid in expired_ids:
            info = self.pending_requests.pop(mid, None)
            if info:
                self.pending_clears.pop((info["session_id"], info["requester"].id), None)
        expired_cooldowns = [uid for uid, until in self.cooldowns.items() if now >= until]
        for uid in expired_cooldowns:
            self.cooldowns.pop(uid, None)

    async def request_clear(
        self,
        ctx: commands.Context,
        session_id: str,
        commander_id: int | None,
        is_commander_fn,
    ) -> None:
        pending_key = (session_id, ctx.author.id)
        now = time.monotonic()
        self._cleanup_expired(now)

        ephemeral_kw = {"ephemeral": True} if isinstance(getattr(ctx, "interaction", None), discord.Interaction) else {}

        if pending_key in self.pending_clears and now <= self.pending_clears[pending_key]:
            await ctx.reply("Yêu cầu xóa dữ liệu của bạn đang chờ Chỉ huy Kett xác nhận rồi ạ.", **ephemeral_kw)
            return

        if not ctx.guild:
            await ctx.reply(
                "Lệnh `!clear` cần Chỉ huy Kett xác nhận, bạn vui lòng dùng lệnh này trong kênh chat của server để em tag Chỉ huy nhé ạ.",
                **ephemeral_kw,
            )
            return

        cooldown_until = self.cooldowns.get(ctx.author.id, 0)
        if now < cooldown_until:
            remaining = int(cooldown_until - now) + 1
            mins, secs = divmod(remaining, 60)
            wait_str = f"{mins} phút {secs} giây" if (mins > 0 and secs) else (f"{mins} phút" if mins > 0 else f"{secs} giây")
            await ctx.reply(
                f"Bạn chỉ có thể dùng lệnh `!clear` mỗi 1 tiếng một lần. Vui lòng chờ thêm **{wait_str}** nữa nhé ạ.",
                **ephemeral_kw,
            )
            return

        commander_mention = f"<@{commander_id}>" if commander_id else None
        if not commander_mention:
            for m in ctx.guild.members:
                if is_commander_fn(m):
                    commander_mention = m.mention
                    break
        commander_mention = commander_mention or "Chỉ huy Kett"

        expires_at = now + self.approval_ttl_seconds
        view = ClearApprovalView(
            manager=self,
            session_id=session_id,
            requester=ctx.author,
            is_commander_fn=is_commander_fn,
            timeout=float(self.approval_ttl_seconds),
        )
        sent_msg = await ctx.reply(
            f"{commander_mention}, thành viên {ctx.author.mention} muốn xóa toàn bộ tin nhắn và hồ sơ ghi nhớ của họ. Chỉ huy hãy bấm nút bên dưới hoặc reply `đồng ý` / `không đồng ý` ạ?",
            allowed_mentions=discord.AllowedMentions(users=True, replied_user=True),
            view=view,
        )
        view.message = sent_msg
        self.cooldowns[ctx.author.id] = now + self.cooldown_seconds
        self.pending_clears[pending_key] = expires_at
        self.pending_requests[sent_msg.id] = {
            "session_id": session_id,
            "requester": ctx.author,
            "expires_at": expires_at,
            "view": view,
            "message": sent_msg,
        }

    async def _finalize_view_on_text_reply(self, info: dict) -> None:
        view = info.get("view")
        sent_msg = info.get("message")
        if view is not None:
            view.disable_all_buttons()
            view.stop()
            if sent_msg is not None and hasattr(sent_msg, "edit"):
                try:
                    await sent_msg.edit(view=view)
                except Exception:
                    pass

    async def handle_reply(self, message: discord.Message, is_commander_fn) -> None:
        ref_id = message.reference.message_id
        req = self.pending_requests.get(ref_id)
        if not req:
            return

        if not is_commander_fn(message.author):
            await message.reply("Chỉ có Chỉ huy Kett mới có quyền đồng ý hoặc không đồng ý yêu cầu xóa dữ liệu này ạ.")
            return

        session_id = req["session_id"]
        requester = req["requester"]
        pending_key = (session_id, requester.id)

        if time.monotonic() > req["expires_at"]:
            self.pending_requests.pop(ref_id, None)
            self.pending_clears.pop(pending_key, None)
            await self._finalize_view_on_text_reply(req)
            await message.reply(f"Yêu cầu xóa dữ liệu của {requester.mention} đã quá hạn rồi ạ.")
            return

        reply_text = message.content.strip()
        if CLEAR_REJECT_RE.search(reply_text):
            self.pending_requests.pop(ref_id, None)
            self.pending_clears.pop(pending_key, None)
            await self._finalize_view_on_text_reply(req)
            await message.reply(f"Dạ rõ thưa Chỉ huy, em sẽ giữ nguyên tin nhắn và hồ sơ của {requester.mention} ạ.")
            return

        if CLEAR_APPROVE_RE.search(reply_text):
            self.pending_requests.pop(ref_id, None)
            self.pending_clears.pop(pending_key, None)
            await asyncio.to_thread(db.clear_history, session_id, str(requester.id))
            await asyncio.to_thread(db.reset_user_memory, str(requester.id))
            await self._finalize_view_on_text_reply(req)
            await message.reply(f"Dạ Chỉ huy, toàn bộ tin nhắn và hồ sơ ghi nhớ của {requester.mention} đã được xóa sạch khỏi hệ thống rồi ạ!")
            return

        await message.reply("Chỉ huy vui lòng bấm nút hoặc reply `đồng ý` / `không đồng ý` vào tin nhắn trên giúp em nhé ạ!")
