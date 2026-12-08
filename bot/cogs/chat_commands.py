import asyncio
import re
import discord
from discord import app_commands
from discord.ext import commands

from chat import ConfirmClearAllView, PromptBuilder, split_discord_message
from config import BotConfig
from data import db
from gemini.serv import GeminiService, search_llm


class ChatCommandsMixin:
    """Nhóm lệnh tra cứu Google (/search), hồ sơ ghi nhớ (!memo), quy tắc ứng xử (!persona) và dọn dữ liệu (!clear)."""

    async def _resolve_persona_target(self, ctx: commands.Context, raw_target: str) -> tuple[str | None, str]:
        cleaned = raw_target.strip()
        mention_match = re.fullmatch(r'<@!?(\d+)>', cleaned)
        if mention_match:
            uid = mention_match.group(1)
        elif cleaned.lower().startswith("id:") and cleaned[3:].isdigit():
            uid = cleaned[3:]
        elif cleaned.isdigit() and len(cleaned) >= 15:
            uid = cleaned
        else:
            return None, cleaned

        user_obj = ctx.guild.get_member(int(uid)) if ctx.guild else None
        if user_obj is None:
            user_obj = self.bot.get_user(int(uid))
        if user_obj is None and hasattr(self.bot, "fetch_user"):
            try:
                user_obj = await self.bot.fetch_user(int(uid))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                user_obj = None
        if user_obj is not None:
            disp = getattr(user_obj, "display_name", None) or getattr(user_obj, "name", None)
            if isinstance(disp, str) and disp:
                return uid, disp
        return uid, f"ID {uid}"

    @commands.hybrid_group(name='memo', fallback='view')
    @app_commands.describe(member="Thành viên cần xem hồ sơ ghi nhớ (để trống để xem của bạn)")
    async def memo_group(self, ctx: commands.Context, member: discord.Member | None = None):
        """Xem danh sách ghi nhớ của bản thân hoặc thành viên khác (dành cho Chỉ huy)."""
        target = member or ctx.author
        if target.id != ctx.author.id and not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới xem được hồ sơ ghi nhớ của người khác ạ.")
            return
        await self.maybe_defer(ctx)

        mem = await asyncio.to_thread(db.get_user_memory, str(target.id))
        pinned_raw = (mem.get("pinned_notes") or "").strip() if mem else ""
        auto_raw = (mem.get("notes") or "").strip() if mem else ""
        pinned_items = [item.strip() for item in pinned_raw.split('|') if item.strip()]
        auto_items = [item.strip() for item in auto_raw.split('|') if item.strip()]
        if not pinned_items and not auto_items:
            await ctx.reply(f"**{target.display_name}** hiện chưa có ghi nhớ nào ạ.")
            return

        lines: list[str] = []
        idx = 1
        if pinned_items:
            lines.append("**Ghi nhớ cố định (Chỉ huy ghim):**")
            for item in pinned_items:
                lines.append(f"`{idx}.` {item}")
                idx += 1
        if auto_items:
            if lines:
                lines.append("")
            lines.append("**Ghi nhớ tự động:**")
            for item in auto_items:
                lines.append(f"`{idx}.` {item}")
                idx += 1

        embeds = PromptBuilder.build_list_embeds(f"Hồ sơ ghi nhớ: {target.display_name}", lines, discord.Color.teal())
        for embed_idx, embed in enumerate(embeds):
            if embed_idx == 0:
                await ctx.reply(embed=embed)
            else:
                await ctx.send(embed=embed)

    @memo_group.command(name='add')
    @app_commands.describe(member="Thành viên muốn thêm ghi nhớ", note="Nội dung cần ghi nhớ")
    async def memo_add(self, ctx: commands.Context, member: discord.Member, *, note: str):
        """Thêm một ghi nhớ cố định mới vào hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền chỉnh sửa hồ sơ ghi nhớ ạ.")
            return
        await self.maybe_defer(ctx)
        role_type = "commander" if self.is_commander(member) else "member"
        added, _ = await asyncio.to_thread(db.append_user_note, str(member.id), note, member.display_name, role_type, True)
        if added:
            session_id = self.memory.get_session_id(ctx.message) if getattr(ctx, "message", None) else f"dm_{member.id}"
            asyncio.create_task(self.memory.store_episodic_memory(session_id, str(member.id), f"{member.display_name}: {note.strip()}"))
            await ctx.reply(f"Dạ Chỉ huy, em đã ghim ghi nhớ cố định cho **{member.display_name}**: `{note}`")
        else:
            await ctx.reply(f"Ghi nhớ này đã tồn tại trong hồ sơ của **{member.display_name}** rồi ạ.")

    @memo_group.command(name='del')
    @app_commands.describe(member="Thành viên muốn xóa ghi nhớ", index="Số thứ tự mục ghi nhớ cần xóa")
    async def memo_del(self, ctx: commands.Context, member: discord.Member, index: commands.Range[int, 1, 100]):
        """Xóa một ghi nhớ lẻ theo số thứ tự trong hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền xóa ghi nhớ ạ.")
            return
        await self.maybe_defer(ctx)
        ok, removed = await asyncio.to_thread(db.remove_user_note_at, str(member.id), index)
        if ok:
            await ctx.reply(f"Dạ Chỉ huy, em đã xóa mục `{index}` (`{removed}`) khỏi hồ sơ của **{member.display_name}**.")
        else:
            await self.reply_ephemeral(ctx, f"Không tìm thấy mục số `{index}` trong hồ sơ của **{member.display_name}**.")

    @memo_group.command(name='set')
    @app_commands.describe(member="Thành viên muốn ghi đè hồ sơ cố định", notes="Toàn bộ nội dung ghi nhớ cố định mới (phân tách bằng dấu |)")
    async def memo_set(self, ctx: commands.Context, member: discord.Member, *, notes: str):
        """Ghi đè toàn bộ ghi nhớ cố định trong hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền cập nhật hồ sơ ghi nhớ ạ.")
            return
        await self.maybe_defer(ctx)
        role_type = "commander" if self.is_commander(member) else "member"
        await asyncio.to_thread(db.set_user_notes, str(member.id), member.display_name, notes.strip(), role_type, True)
        await ctx.reply(f"Dạ Chỉ huy, em đã cập nhật lại ghi nhớ cố định của **{member.display_name}**.")

    @commands.hybrid_group(name='persona', fallback='list')
    async def persona_group(self, ctx: commands.Context):
        """Xem danh sách quy tắc ứng xử đặc biệt theo User ID (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền quản lý quy tắc ứng xử ạ.")
            return
        await self.maybe_defer(ctx)
        rules = await asyncio.to_thread(db.list_persona_rules)
        if not rules:
            await ctx.reply("Hiện chưa có quy tắc ứng xử riêng nào trong cơ sở dữ liệu.")
            return
        lines = []
        for r in rules:
            t_name = r["target_name"]
            if t_name.startswith("id:"):
                uid = t_name[3:]
                label = r.get("display_label") or uid
                lines.append(f"• **{label}** (ID `{uid}`): {r['rule_text']}")
            else:
                lines.append(f"• **{t_name}** *(tên cũ - không còn hiệu lực, hãy đặt lại bằng User ID)*: {r['rule_text']}")
        embeds = PromptBuilder.build_list_embeds("Quy tắc ứng xử riêng", lines, discord.Color.purple())
        for idx, embed in enumerate(embeds):
            if idx == 0:
                await ctx.reply(embed=embed)
            else:
                await ctx.send(embed=embed)

    @persona_group.command(name='set')
    @app_commands.describe(target_user="@mention hoặc Discord User ID của thành viên", rule_text="Quy tắc ứng xử riêng muốn áp dụng")
    async def persona_set(self, ctx: commands.Context, target_user: str, *, rule_text: str):
        """Thêm hoặc sửa quy tắc ứng xử riêng bằng User ID hoặc @mention."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền chỉnh sửa quy tắc ứng xử ạ.")
            return
        uid, label = await self._resolve_persona_target(ctx, target_user)
        if not uid:
            await self.reply_ephemeral(
                ctx,
                "Để tránh giả mạo bằng nickname, Chỉ huy vui lòng nhập **User ID** hoặc **@mention** nhé ạ "
                "(VD: `!persona set 123456789012345678 <quy tắc>` hoặc `!persona set @user <quy tắc>`).",
            )
            return
        await self.maybe_defer(ctx)
        await asyncio.to_thread(db.set_persona_rule, label, rule_text, uid, label)
        await ctx.reply(f"Dạ Chỉ huy, em đã lưu quy tắc ứng xử riêng cho **{label}** (ID `{uid}`) rồi ạ.")

    @persona_group.command(name='del')
    @app_commands.describe(target_user="@mention, User ID hoặc tên cũ cần xóa quy tắc")
    async def persona_del(self, ctx: commands.Context, target_user: str):
        """Xóa quy tắc ứng xử riêng theo User ID, @mention hoặc tên cũ."""
        if not self.is_commander(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ có Chỉ huy Kett mới có quyền xóa quy tắc ứng xử ạ.")
            return
        await self.maybe_defer(ctx)
        uid, label = await self._resolve_persona_target(ctx, target_user)
        removed = await asyncio.to_thread(db.delete_persona_rule, label, uid)
        if removed:
            target_desc = f"**{label}** (ID `{uid}`)" if uid else f"**{label}**"
            await ctx.reply(f"Dạ Chỉ huy, em đã xóa quy tắc riêng của {target_desc}.")
        else:
            await self.reply_ephemeral(ctx, f"Không tìm thấy quy tắc nào cho **{label}**.")

    @commands.hybrid_command(name='clear', aliases=['cleardata', 'reset'])
    @app_commands.describe(extra="Để trống để xóa kênh, nhập @user / User ID, hoặc 'all' để xóa toàn hệ thống")
    async def clear_data(self, ctx: commands.Context, *, extra: str = ""):
        """Xóa lịch sử trò chuyện và hồ sơ ghi nhớ."""
        session_id = self.memory.get_session_id(ctx.message)
        if not self.is_commander(ctx.author):
            await self.approvals.request_clear(ctx, session_id, self.commander_id, self.is_commander)
            return

        cleaned_extra = extra.strip()
        if cleaned_extra.lower() == "all":
            view = ConfirmClearAllView(self.approvals, self.is_commander, timeout=30.0)
            sent_msg = await ctx.reply(
                "Chỉ huy có chắc chắn muốn **xóa sạch toàn bộ tin nhắn và hồ sơ ghi nhớ trên toàn hệ thống** không ạ? Thao tác này không thể hoàn tác.",
                view=view,
            )
            view.message = sent_msg
            return

        is_slash = isinstance(getattr(ctx, "interaction", None), discord.Interaction)
        valid_mentions: list[discord.User | discord.Member] = []
        raw_target_ids: list[str] = []

        if not is_slash and getattr(ctx, "message", None):
            valid_mentions = [m for m in getattr(ctx.message, "mentions", []) if m != self.bot.user]

        for uid_str in re.findall(r'<@!?(\d+)>', cleaned_extra):
            if uid_str not in raw_target_ids:
                raw_target_ids.append(uid_str)

        for tok in cleaned_extra.split():
            if tok.isdigit() and len(tok) >= 15 and tok not in raw_target_ids:
                raw_target_ids.append(tok)

        seen_ids = {str(m.id) for m in valid_mentions}
        missing_ids: list[str] = []
        for uid_str in raw_target_ids:
            if uid_str in seen_ids:
                continue
            uid_int = int(uid_str)
            member_obj = ctx.guild.get_member(uid_int) if ctx.guild else None
            if member_obj is None:
                member_obj = self.bot.get_user(uid_int)
            if member_obj is not None:
                if member_obj != self.bot.user:
                    valid_mentions.append(member_obj)
                    seen_ids.add(uid_str)
            else:
                missing_ids.append(uid_str)

        if cleaned_extra and not valid_mentions and not missing_ids:
            await self.reply_ephemeral(
                ctx,
                "Tham số không hợp lệ ạ. Hãy để trống để xóa kênh hiện tại, truyền `@user` / User ID, hoặc `all` để xóa toàn hệ thống.",
            )
            return

        await self.maybe_defer(ctx)

        if valid_mentions or missing_ids:
            target_labels: list[str] = []
            for target in valid_mentions:
                await asyncio.to_thread(db.clear_history, session_id, str(target.id))
                await asyncio.to_thread(db.reset_user_memory, str(target.id))
                target_labels.append(f"**{target.display_name}**")
            for target_id in missing_ids:
                await asyncio.to_thread(db.clear_history, session_id, target_id)
                await asyncio.to_thread(db.reset_user_memory, target_id)
                target_labels.append(f"ID `{target_id}`")
            await ctx.reply(
                f"Dạ Chỉ huy, toàn bộ tin nhắn và hồ sơ ghi nhớ của {', '.join(target_labels)} đã được xóa sạch theo lệnh rồi ạ!"
            )
        else:
            await asyncio.to_thread(db.clear_history, session_id)
            await asyncio.to_thread(db.reset_user_memory, str(ctx.author.id))
            await ctx.reply("Em sẽ không quên chỉ huy đâu... Lịch sử trò chuyện của kênh và hồ sơ ký ức đã được làm mới hoàn toàn!")

    @commands.hybrid_command(name='search', aliases=['google', 'tim'])
    @app_commands.describe(query="Nội dung hoặc câu hỏi cần LuLu tra cứu bằng Google Search")
    async def search_web(self, ctx: commands.Context, *, query: str):
        """Tra cứu thông tin thời gian thực bằng Google Search Grounding."""
        clean_query = (query or "").strip()
        if not clean_query:
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng nhập nội dung cần tra cứu nhé ạ.")
            return

        bot_cfg = getattr(self.bot, "config", None)
        if isinstance(bot_cfg, BotConfig) and not bot_cfg.enable_search_grounding:
            await self.reply_ephemeral(ctx, "Tính năng Google Search hiện đang tạm tắt trong cấu hình bot ạ.")
            return

        if hasattr(self, "_is_chat_rate_limited") and self._is_chat_rate_limited(ctx.author):
            await self.reply_ephemeral(ctx, "Chỉ huy vui lòng chờ vài giây rồi tra cứu tiếp nhé ạ.")
            return

        await self.maybe_defer(ctx)

        tz_name = bot_cfg.timezone_name if isinstance(bot_cfg, BotConfig) else "Asia/Ho_Chi_Minh"
        search_model = bot_cfg.search_model if isinstance(bot_cfg, BotConfig) else None
        current_time_text = PromptBuilder.format_current_time(tz_name)

        try:
            text, sources, queries = await asyncio.to_thread(
                search_llm,
                clean_query,
                current_time_text=current_time_text,
                model_name=search_model,
            )
        except Exception as e:
            print(f"[LuLu Search Error] {e}")
            await ctx.reply(
                f"Dạ xin lỗi Chỉ huy, tra cứu Google Search đang gặp lỗi từ API hoặc hết hạn mức tìm kiếm ạ (`{type(e).__name__}`)."
            )
            return

        answer = (text or "").strip() or "Em không tìm thấy thông tin phù hợp cho yêu cầu này ạ."
        chunks = split_discord_message(answer)
        if sources:
            footer = GeminiService.format_sources_footer(sources)
        elif not queries:
            footer = "-# Lưu ý: Google Search chưa được model kích hoạt cho truy vấn này."
        else:
            footer = ""

        if footer:
            if len(chunks[-1]) + 2 + len(footer) <= 1950:
                chunks[-1] = f"{chunks[-1]}\n\n{footer}"
            else:
                chunks.append(footer)

        for idx, chunk in enumerate(chunks):
            if idx == 0:
                await ctx.reply(chunk)
            else:
                await ctx.send(chunk)
