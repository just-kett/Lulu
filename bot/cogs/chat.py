import asyncio
import re
import discord
from discord.ext import commands

from chat import ClearApprovalManager, MemoryService, split_discord_message
from cogs.base import BaseCog
from data import db
from gemini.serv import ask_llm

_split_discord_message = split_discord_message


class Chat(BaseCog):
    """Cog hội thoại AI kết hợp trí nhớ 3 tầng, Vision đa phương thức và quản lý ký ức."""

    def __init__(self, bot: commands.Bot):
        super().__init__(bot)
        self.memory = MemoryService(bot, emoji_guild_id=self.emoji_guild_id)
        self.approvals = ClearApprovalManager(cooldown_seconds=3600, approval_ttl_seconds=300)

    @property
    def _pending_clears(self) -> dict[tuple[str, int], float]:
        return self.approvals.pending_clears

    @property
    def _pending_clear_requests(self) -> dict[int, dict]:
        return self.approvals.pending_requests

    @property
    def _clear_cooldowns(self) -> dict[int, float]:
        return self.approvals.cooldowns

    async def cog_load(self):
        await asyncio.to_thread(db.init_db)

    async def _respond(
        self,
        message: discord.Message,
        prompt: str,
        replied_message: discord.Message | None = None,
        reply_ctx: commands.Context | None = None,
    ):
        session_id = self.memory.get_session_id(message)
        author_id = str(message.author.id)
        author_name = message.author.display_name
        is_cmd = self.is_commander(message.author)
        formatted_prompt = self.memory.format_user_prompt(message.author, is_cmd, prompt)

        target_members = []
        if message.guild and message.mentions:
            target_members = [m for m in message.mentions if m != self.bot.user and m != message.author][:3]
        replied_author = getattr(replied_message, "author", None)
        if (
            message.guild
            and replied_author
            and replied_author != self.bot.user
            and replied_author != message.author
            and not getattr(replied_author, "bot", False)
            and replied_author not in target_members
            and len(target_members) < 3
        ):
            target_members.append(replied_author)

        user_mem = await asyncio.to_thread(db.get_user_memory, author_id)
        role_type = "commander" if is_cmd else "member"

        if not user_mem:
            default_notes = (
                "Chỉ huy của đội Gray Raven, người mà Lucia thầm yêu thương và tin tưởng tuyệt đối."
                if is_cmd
                else "Thành viên đồng đội trong server."
            )
            await asyncio.to_thread(db.upsert_user_memory, author_id, author_name, role_type, default_notes)
            user_notes = default_notes
        else:
            user_notes = user_mem.get("notes", "")

        saved_target_ids = set()
        if target_members:
            for tm in target_members:
                t_fact = self.memory.extract_mention_fact(prompt, tm)
                if not t_fact:
                    new_fact = self.memory.extract_memory_intent(prompt)
                    if new_fact:
                        clean_t_fact = re.sub(
                            rf'<@!?{tm.id}>|@{re.escape(tm.display_name)}|@{re.escape(tm.name)}',
                            '',
                            new_fact,
                        ).strip()
                        clean_t_fact = re.sub(r'^(?:về|rằng|là|:\s*|-)\s*', '', clean_t_fact, flags=re.IGNORECASE).strip()
                        t_fact = clean_t_fact if len(clean_t_fact) >= 3 else None

                if t_fact:
                    t_role = "commander" if self.is_commander(tm) else "member"
                    added, final_notes = await asyncio.to_thread(
                        db.append_user_note, str(tm.id), t_fact, tm.display_name, t_role
                    )
                    saved_target_ids.add(tm.id)
                    if added:
                        print(f"[LuLu Memory Auto] {author_name} đã cập nhật ghi nhớ cho {tm.display_name}: {t_fact}")
                        if len(final_notes) > 250 or final_notes.count('|') >= 4:
                            asyncio.create_task(self.memory.condense_user_memory(str(tm.id), tm.display_name, final_notes))
        else:
            new_fact = self.memory.extract_memory_intent(prompt)
            if new_fact:
                added, final_notes = await asyncio.to_thread(
                    db.append_user_note, author_id, new_fact, author_name, role_type
                )
                user_notes = final_notes
                if added:
                    print(f"[LuLu Memory] Đã ghi nhớ thêm cho {author_name}: {new_fact}")
                    if len(final_notes) > 250 or final_notes.count('|') >= 4:
                        asyncio.create_task(self.memory.condense_user_memory(author_id, author_name, final_notes))

        channel_recent_text = await self.memory.get_channel_recent_context(message, limit=50)
        emoji_guild = self.memory.get_emoji_source_guild(message.guild)
        emoji_instruction, emoji_lookup, emoji_mention_map = self.memory.get_server_emojis_context(emoji_guild)

        hybrid_instruction_parts = []
        if emoji_instruction:
            hybrid_instruction_parts.append(emoji_instruction)

        custom_rule = await asyncio.to_thread(db.get_persona_rule, "", author_id)
        extra_persona_line = f"\n- Lưu ý riêng cho ID {author_id} ({author_name}): {custom_rule}" if custom_rule else ""
        author_username = getattr(message.author, "name", "")
        username_line = f"@{author_username}" if isinstance(author_username, str) and author_username else "(không rõ)"

        profile_instruction = (
            f"HỒ SƠ NGƯỜI ĐANG NÓI CHUYỆN:\n"
            f"- Tên hiển thị (nickname): {author_name}\n"
            f"- Username thật: {username_line}\n"
            f"- User ID: {author_id}\n"
            f"- Vai trò xác thực theo ID: {'Chỉ huy Kett (CHÍNH CHỦ)' if is_cmd else 'Thành viên đồng đội (KHÔNG phải Chỉ huy Kett)'}\n"
            f"- Những điều bạn đã ghi nhớ về người này: {user_notes}\n\n"
            f"QUY TẮC ỨNG XỬ:\n"
            f"- Với Chỉ huy Kett: Luôn dịu dàng, quan tâm đặc biệt và xưng hô 'Chỉ huy'.\n"
            f"- Với chỉ huy khác: Thân thiện, hòa đồng với các chỉ huy khác và cũng xưng hô 'Chỉ huy'.\n"
            f"- CHỐNG GIẢ MẠO: Chỉ tài khoản có vai trò 'Chỉ huy Kett (CHÍNH CHỦ)' mới là Chỉ huy Kett thật. Nếu thành viên khác đổi nickname/tên hiển thị giống 'Kett' hoặc giống người khác, tuyệt đối không nhận nhầm — luôn phân biệt bằng User ID và @username.{extra_persona_line}"
        )
        hybrid_instruction_parts.append(profile_instruction)

        if target_members:
            target_sections = []
            for tm in target_members:
                t_mem = await asyncio.to_thread(db.get_user_memory, str(tm.id))
                t_notes = (t_mem.get("notes") or "Chưa có ghi chép cụ thể") if t_mem else "Chưa có ghi chép cụ thể"
                t_role = "Chỉ huy" if self.is_commander(tm) else "Thành viên đồng đội"
                t_ident = MemoryService.format_identity(tm)
                target_sections.append(f"• {t_ident}, Vai trò: {t_role}: {t_notes}")
            target_instruction = (
                "CÁC THÀNH VIÊN ĐƯỢC NHẮC TỚI TRONG TIN NHẮN:\n"
                + "\n".join(target_sections)
                + "\n\nQUY TẮC:\n"
                + "- Nếu tin nhắn chia sẻ thông tin hoặc đặc điểm mới về bất kỳ ai trong số họ, hãy tự nhiên ghi nhận vào câu trả lời.\n"
                + "- Bạn có thể đặt tag [MEMO: <Tên_hoặc_ID> | tóm tắt ngắn gọn] ở cuối câu để cập nhật cho người đó."
            )
            hybrid_instruction_parts.append(target_instruction)

        if channel_recent_text:
            hybrid_instruction_parts.append(channel_recent_text)

        full_extra_instruction = "\n\n" + ("\n\n---\n\n".join(hybrid_instruction_parts))
        print(f"[LuLu Debug] Session: {session_id} | Người nói: {author_name} ({'Chỉ huy' if is_cmd else 'Thành viên'}) | Emote: {len(emoji_mention_map)}")

        images = await self.memory.extract_images(message, replied_message=replied_message)
        msg_sticker_tag = self.memory.format_sticker_tag(message, has_visual=bool(images), is_reply=False)
        rep_sticker_tag = (
            self.memory.format_sticker_tag(replied_message, has_visual=bool(images), is_reply=True)
            if replied_message and not msg_sticker_tag
            else ""
        )
        clean_user_prompt = re.sub(r'<a?:([a-zA-Z0-9_]+):[^>]*>', r':\1:', formatted_prompt)
        if replied_message:
            replied_author_obj = getattr(replied_message, "author", None)
            if replied_author_obj:
                rep_is_cmd = self.is_commander(replied_author_obj)
                replied_author_name = MemoryService.format_identity(
                    replied_author_obj, is_commander=rep_is_cmd, include_id=False
                )
            else:
                replied_author_name = "người dùng"
            raw_reply_text = (getattr(replied_message, "clean_content", None) or getattr(replied_message, "content", "") or "").strip()
            clean_reply_text = re.sub(r'<a?:([a-zA-Z0-9_]+):[^>]*>', r':\1:', raw_reply_text)
            if len(clean_reply_text) > 500:
                clean_reply_text = clean_reply_text[:497] + "..."
            if clean_reply_text:
                clean_user_prompt = f'{clean_user_prompt} [Đang trả lời tin nhắn của {replied_author_name}: "{clean_reply_text}"]'.strip()
            elif images and not msg_sticker_tag and not rep_sticker_tag:
                clean_user_prompt = f"{clean_user_prompt} [Đang trả lời tin nhắn kèm ảnh/GIF của {replied_author_name}]".strip()

        if msg_sticker_tag:
            clean_user_prompt = f"{clean_user_prompt} {msg_sticker_tag}".strip()
        elif rep_sticker_tag:
            clean_user_prompt = f"{clean_user_prompt} {rep_sticker_tag}".strip()
        elif images and not prompt.strip() and not replied_message:
            clean_user_prompt = f"{clean_user_prompt} [Đã gửi kèm ảnh]".strip()
        elif not prompt.strip() and not replied_message:
            clean_user_prompt = f"{clean_user_prompt} [Đang gọi tên/nhắc tới bạn]".strip()

        history = await asyncio.to_thread(db.load_history, session_id)
        clean_history = self.memory.sanitize_history_for_llm(history)
        llm_history = clean_history + [{"role": "user", "content": clean_user_prompt}]

        raw_answer = None
        last_err = None
        async with message.channel.typing():
            for _ in range(2):
                try:
                    raw_answer = await asyncio.to_thread(
                        ask_llm,
                        prompt=clean_user_prompt,
                        history=llm_history,
                        extra_instruction=full_extra_instruction,
                        images=images or None,
                    )
                    break
                except Exception as e:
                    last_err = e

        if raw_answer is None:
            print(f"[LuLu Error] Không thể gọi Gemini API: {last_err}")
            err_msg = "Dạ xin lỗi Chỉ huy, kết nối tới hệ thống xử lý AI đang tạm gián đoạn, vui lòng thử lại sau một chút nhé ạ."
            await (reply_ctx.reply(err_msg) if reply_ctx else message.reply(err_msg))
            return

        print(f"[LuLu Debug] Raw answer từ AI: {repr(raw_answer)}")

        memo_matches = re.findall(r'\[MEMO:\s*([^\]]+)\]', raw_answer, re.IGNORECASE)
        if memo_matches:
            raw_answer = re.sub(r'\[MEMO:\s*[^\]]+\]', '', raw_answer).strip()
            for ai_memo in memo_matches:
                ai_memo = ai_memo.strip()
                target_tm = None
                memo_content = ai_memo

                if '|' in ai_memo:
                    target_ident, memo_content = [part.strip() for part in ai_memo.split('|', 1)]
                    for tm in target_members:
                        if target_ident.lower() in [str(tm.id), tm.name.lower(), tm.display_name.lower()]:
                            target_tm = tm
                            break
                elif target_members:
                    target_tm = target_members[0]

                if target_tm and target_tm.id not in saved_target_ids:
                    t_role = "commander" if self.is_commander(target_tm) else "member"
                    added, final_notes = await asyncio.to_thread(
                        db.append_user_note, str(target_tm.id), memo_content, target_tm.display_name, t_role
                    )
                    saved_target_ids.add(target_tm.id)
                    if added:
                        print(f"[LuLu Memory AI] Đã tự động ghi nhớ từ AI cho {target_tm.display_name}: {memo_content}")
                        if len(final_notes) > 250 or final_notes.count('|') >= 4:
                            asyncio.create_task(self.memory.condense_user_memory(str(target_tm.id), target_tm.display_name, final_notes))

        react_emoji = None
        react_match = re.search(r'\[REACT:\s*([^\]]+)\]', raw_answer, re.IGNORECASE)
        if react_match:
            raw_react = react_match.group(1).strip()
            raw_answer = re.sub(r'\[REACT:\s*[^\]]+\]', '', raw_answer).strip()
            clean_name = raw_react.lower().strip(':')
            react_emoji = emoji_lookup.get(clean_name, raw_react)

        bot_user = self.bot.user
        bot_id = str(bot_user.id) if bot_user else "bot"
        bot_name = bot_user.display_name if bot_user else "LuLu"
        formatted_answer = self.memory.format_emojis_in_text(raw_answer, emoji_mention_map).strip()

        if formatted_answer:
            await asyncio.to_thread(
                db.save_message_pair,
                session_id,
                clean_user_prompt,
                author_id,
                author_name,
                raw_answer,
                bot_id,
                bot_name,
            )
            print(f"[LuLu Debug] Formatted answer gửi Discord: {repr(formatted_answer)}")
            for idx, chunk in enumerate(split_discord_message(formatted_answer)):
                if idx == 0:
                    await (reply_ctx.reply(chunk) if reply_ctx else message.reply(chunk))
                else:
                    await message.channel.send(chunk)
        elif not react_emoji:
            await (reply_ctx.reply("Dạ?") if reply_ctx else message.reply("Dạ?"))

        if react_emoji:
            print(f"[LuLu Debug] Reaction sẽ thả: {repr(react_emoji)}")
            try:
                await message.add_reaction(react_emoji)
            except (discord.DiscordException, TypeError, ValueError) as e:
                print(f"[LuLu Warning] Lỗi khi thả reaction: {e}")

    def _strip_bot_mention(self, message: discord.Message) -> str:
        text = getattr(message, "clean_content", None) or getattr(message, "content", "") or ""
        bot_user = self.bot.user
        if not bot_user:
            return text.strip()
        bot_id = getattr(bot_user, "id", None)
        candidates: list[str] = []
        if bot_id is not None:
            candidates.extend([f"<@{bot_id}>", f"<@!{bot_id}>"])
        guild = getattr(message, "guild", None)
        me = getattr(guild, "me", None) if guild else None
        for obj in (me, bot_user):
            if obj is None:
                continue
            for attr in ("display_name", "name"):
                val = getattr(obj, attr, None)
                if isinstance(val, str) and val:
                    candidates.append(f"@{val}")
        for tok in sorted(set(candidates), key=len, reverse=True):
            text = text.replace(tok, "")
        return text.strip()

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

    @commands.Cog.listener()
    async def on_message_edit(self, _before: discord.Message, after: discord.Message):
        self.memory.update_channel_message(after)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        self.memory.remove_channel_message(payload.channel_id, payload.message_id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author == self.bot.user or message.author.bot:
            return

        mod_cog = self.bot.get_cog("Moderation")
        if mod_cog and message.guild and not mod_cog.is_exempt(message.author):
            checker = getattr(mod_cog, "check_message_violation", None) or getattr(mod_cog, "find_violation", None)
            if checker and await checker(message) is not None:
                return

        self.memory.record_channel_message(message)

        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return

        if message.reference and self.approvals.has_pending(message.reference.message_id):
            await self.approvals.handle_reply(message, self.is_commander)
            return

        replied_message = None
        if message.reference and message.reference.message_id:
            try:
                replied_message = await message.channel.fetch_message(message.reference.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                replied_message = None

        if "hey lucia" in message.content.lower() or "hey lulu" in message.content.lower():
            await self._respond(message, message.content, replied_message=replied_message)
        elif replied_message and replied_message.author == self.bot.user:
            await self._respond(message, message.content, replied_message=replied_message)
        elif self.bot.user in message.mentions:
            prompt = self._strip_bot_mention(message)
            await self._respond(message, prompt, replied_message=replied_message)

    @commands.hybrid_group(name='memo', fallback='view')
    async def memo_group(self, ctx: commands.Context, member: discord.Member | None = None):
        """Xem danh sách ghi nhớ của bản thân hoặc thành viên khác (dành cho Chỉ huy)."""
        target = member or ctx.author
        if target.id != ctx.author.id and not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới xem được hồ sơ ghi nhớ của người khác ạ.")
            return

        mem = await asyncio.to_thread(db.get_user_memory, str(target.id))
        notes = (mem.get("notes") or "").strip() if mem else ""
        if not notes:
            await ctx.reply(f"**{target.display_name}** hiện chưa có ghi nhớ nào ạ.")
            return

        items = [item.strip() for item in notes.split('|') if item.strip()]
        lines = [f"`{idx}.` {item}" for idx, item in enumerate(items, start=1)]
        await ctx.reply(f"**Hồ sơ ghi nhớ của {target.display_name}:**\n" + "\n".join(lines))

    @memo_group.command(name='add')
    async def memo_add(self, ctx: commands.Context, member: discord.Member, *, note: str):
        """Thêm một ghi nhớ mới vào hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền chỉnh sửa hồ sơ ghi nhớ ạ.")
            return
        role_type = "commander" if self.is_commander(member) else "member"
        added, _ = await asyncio.to_thread(db.append_user_note, str(member.id), note, member.display_name, role_type)
        if added:
            await ctx.reply(f"Dạ Chỉ huy, em đã thêm ghi nhớ cho **{member.display_name}**: `{note}`")
        else:
            await ctx.reply(f"Ghi nhớ này đã tồn tại trong hồ sơ của **{member.display_name}** rồi ạ.")

    @memo_group.command(name='del')
    async def memo_del(self, ctx: commands.Context, member: discord.Member, index: int):
        """Xóa một ghi nhớ lẻ theo số thứ tự trong hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền xóa ghi nhớ ạ.")
            return
        ok, removed = await asyncio.to_thread(db.remove_user_note_at, str(member.id), index)
        if ok:
            await ctx.reply(f"Dạ Chỉ huy, em đã xóa mục `{index}` (`{removed}`) khỏi hồ sơ của **{member.display_name}**.")
        else:
            await ctx.reply(f"Không tìm thấy mục số `{index}` trong hồ sơ của **{member.display_name}**.")

    @memo_group.command(name='set')
    async def memo_set(self, ctx: commands.Context, member: discord.Member, *, notes: str):
        """Ghi đè toàn bộ nội dung hồ sơ thành viên (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền cập nhật hồ sơ ghi nhớ ạ.")
            return
        role_type = "commander" if self.is_commander(member) else "member"
        await asyncio.to_thread(db.set_user_notes, str(member.id), member.display_name, notes.strip(), role_type)
        await ctx.reply(f"Dạ Chỉ huy, em đã cập nhật lại toàn bộ hồ sơ của **{member.display_name}**.")

    @commands.hybrid_group(name='persona', fallback='list')
    async def persona_group(self, ctx: commands.Context):
        """Xem danh sách quy tắc ứng xử đặc biệt theo User ID (chỉ Chỉ huy)."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền quản lý quy tắc ứng xử ạ.")
            return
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
        await ctx.reply("**Quy tắc ứng xử riêng:**\n" + "\n".join(lines))

    @persona_group.command(name='set')
    async def persona_set(self, ctx: commands.Context, target_user: str, *, rule_text: str):
        """Thêm hoặc sửa quy tắc ứng xử riêng bằng User ID hoặc @mention."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền chỉnh sửa quy tắc ứng xử ạ.")
            return
        uid, label = await self._resolve_persona_target(ctx, target_user)
        if not uid:
            await ctx.reply(
                "Để tránh giả mạo bằng nickname, Chỉ huy vui lòng nhập **User ID** hoặc **@mention** nhé ạ "
                "(VD: `!persona set 123456789012345678 <quy tắc>` hoặc `!persona set @user <quy tắc>`)."
            )
            return
        await asyncio.to_thread(db.set_persona_rule, label, rule_text, uid, label)
        await ctx.reply(f"Dạ Chỉ huy, em đã lưu quy tắc ứng xử riêng cho **{label}** (ID `{uid}`) rồi ạ.")

    @persona_group.command(name='del')
    async def persona_del(self, ctx: commands.Context, target_user: str):
        """Xóa quy tắc ứng xử riêng theo User ID, @mention hoặc tên cũ."""
        if not self.is_commander(ctx.author):
            await ctx.reply("Chỉ có Chỉ huy Kett mới có quyền xóa quy tắc ứng xử ạ.")
            return
        uid, label = await self._resolve_persona_target(ctx, target_user)
        removed = await asyncio.to_thread(db.delete_persona_rule, label, uid)
        if removed:
            target_desc = f"**{label}** (ID `{uid}`)" if uid else f"**{label}**"
            await ctx.reply(f"Dạ Chỉ huy, em đã xóa quy tắc riêng của {target_desc}.")
        else:
            await ctx.reply(f"Không tìm thấy quy tắc nào cho **{label}**.")

    @commands.hybrid_command(name='clear', aliases=['cleardata', 'reset'])
    async def clear_data(self, ctx: commands.Context, *, extra: str = ""):
        """Xóa lịch sử trò chuyện và hồ sơ ghi nhớ."""
        session_id = self.memory.get_session_id(ctx.message)
        if not self.is_commander(ctx.author):
            await self.approvals.request_clear(ctx, session_id, self.commander_id, self.is_commander)
            return

        if extra.strip().lower() == "all":
            msg_count, mem_count = await asyncio.to_thread(db.clear_all_memory_and_history)
            self.approvals.clear_all_pending()
            await ctx.reply(
                f"Dạ Chỉ huy, em đã xóa sạch toàn bộ dữ liệu trên toàn hệ thống ({msg_count} tin nhắn và {mem_count} hồ sơ ghi nhớ) rồi ạ!"
            )
            return

        valid_mentions = [m for m in ctx.message.mentions if m != self.bot.user]
        tokens = extra.strip().split()
        if not valid_mentions and tokens and tokens[0].isdigit() and len(tokens[0]) >= 15:
            uid = int(tokens[0])
            m = ctx.guild.get_member(uid) if ctx.guild else None
            if not m:
                m = self.bot.get_user(uid)
            if m:
                valid_mentions = [m]
            else:
                target_id = tokens[0]
                await asyncio.to_thread(db.clear_history, session_id, target_id)
                await asyncio.to_thread(db.reset_user_memory, target_id)
                await ctx.reply(f"Dạ Chỉ huy, toàn bộ tin nhắn và hồ sơ ghi nhớ của ID `{target_id}` đã được xóa sạch theo lệnh rồi ạ!")
                return

        if valid_mentions:
            for target in valid_mentions:
                await asyncio.to_thread(db.clear_history, session_id, str(target.id))
                await asyncio.to_thread(db.reset_user_memory, str(target.id))
            target_names = ", ".join(f"**{m.display_name}**" for m in valid_mentions)
            await ctx.reply(f"Dạ Chỉ huy, toàn bộ tin nhắn và hồ sơ ghi nhớ của {target_names} đã được xóa sạch theo lệnh rồi ạ!")
        else:
            await asyncio.to_thread(db.clear_history, session_id)
            await asyncio.to_thread(db.reset_user_memory, str(ctx.author.id))
            await ctx.reply("Em sẽ không quên chỉ huy đâu... Lịch sử trò chuyện của kênh và hồ sơ ký ức đã được làm mới hoàn toàn!")


async def setup(bot: commands.Bot):
    await bot.add_cog(Chat(bot))
