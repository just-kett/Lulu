import asyncio
import re
import time
import discord
from discord import app_commands
from discord.ext import commands

from chat import ClearApprovalManager, ConfirmClearAllView, MemoryService, split_discord_message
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
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._user_chat_cooldowns: dict[int, float] = {}
        self._chat_cooldown_seconds: float = 2.5

    def _get_user_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            if len(self._user_locks) > 256:
                idle_keys = [uid for uid, lk in self._user_locks.items() if not lk.locked()]
                for uid in idle_keys[:128]:
                    self._user_locks.pop(uid, None)
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def _is_chat_rate_limited(self, author: discord.User | discord.Member) -> bool:
        if self.is_commander(author):
            return False
        now = time.monotonic()
        if len(self._user_chat_cooldowns) > 256:
            expired = [uid for uid, until in self._user_chat_cooldowns.items() if now >= until]
            for uid in expired:
                self._user_chat_cooldowns.pop(uid, None)
        until = self._user_chat_cooldowns.get(author.id, 0.0)
        if now < until:
            return True
        self._user_chat_cooldowns[author.id] = now + self._chat_cooldown_seconds
        return False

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

    @staticmethod
    def _format_member_notes(mem: dict | None, empty_fallback: str = "") -> str:
        if not mem:
            return empty_fallback
        pinned = (mem.get("pinned_notes") or "").strip()
        auto = (mem.get("notes") or "").strip()
        if pinned and auto:
            return f"[Cố định]: {pinned} | [Tự động]: {auto}"
        return pinned or auto or empty_fallback

    async def _respond(
        self,
        message: discord.Message,
        prompt: str,
        replied_message: discord.Message | None = None,
        reply_ctx: commands.Context | None = None,
    ):
        async with self._get_user_lock(message.author.id):
            await self._process_respond(message, prompt, replied_message=replied_message, reply_ctx=reply_ctx)

    async def _process_respond(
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

        explicit_mentions = []
        if message.guild and message.mentions:
            explicit_mentions = [m for m in message.mentions if m != self.bot.user and m != message.author][:3]
        target_members = list(explicit_mentions)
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
            user_mem = {"notes": default_notes, "pinned_notes": ""}
        user_notes = self._format_member_notes(user_mem)

        saved_target_ids = set()
        if is_cmd and explicit_mentions:
            for tm in explicit_mentions:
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
                        t_fact = clean_t_fact if len(clean_t_fact) >= 4 else None

                if t_fact:
                    t_role = "commander" if self.is_commander(tm) else "member"
                    added, final_notes = await asyncio.to_thread(
                        db.append_user_note, str(tm.id), t_fact, tm.display_name, t_role
                    )
                    saved_target_ids.add(tm.id)
                    if added:
                        print(f"[LuLu Memory Auto] {author_name} đã cập nhật ghi nhớ cho {tm.display_name}: {t_fact}")
                        asyncio.create_task(self.memory.store_episodic_memory(session_id, str(tm.id), f"{tm.display_name}: {t_fact}"))
                        if len(final_notes) > 250 or final_notes.count('|') >= 4:
                            asyncio.create_task(self.memory.condense_user_memory(str(tm.id), tm.display_name, final_notes))
        elif not explicit_mentions:
            new_fact = self.memory.extract_memory_intent(prompt)
            if new_fact:
                added, final_notes = await asyncio.to_thread(
                    db.append_user_note, author_id, new_fact, author_name, role_type
                )
                user_mem["notes"] = final_notes
                user_notes = self._format_member_notes(user_mem)
                if added:
                    print(f"[LuLu Memory] Đã ghi nhớ thêm cho {author_name}: {new_fact}")
                    asyncio.create_task(self.memory.store_episodic_memory(session_id, author_id, f"{author_name}: {new_fact}"))
                    if len(final_notes) > 250 or final_notes.count('|') >= 4:
                        asyncio.create_task(self.memory.condense_user_memory(author_id, author_name, final_notes))

        history = await asyncio.to_thread(db.load_history, session_id)
        history_user_texts: set[str] = set()
        for item in history:
            if item.get("role") == "user":
                raw_txt = (item.get("content") or "").strip()
                if "]: " in raw_txt:
                    raw_txt = raw_txt.split("]: ", 1)[1].strip()
                if raw_txt:
                    history_user_texts.add(raw_txt.lower())

        channel_recent_text = await self.memory.get_channel_recent_context(
            message, limit=25, exclude_texts=history_user_texts
        )
        try:
            session_summary = await asyncio.to_thread(db.get_session_summary, session_id)
            if not isinstance(session_summary, str):
                session_summary = ""
        except Exception:
            session_summary = ""

        episodic_hits = await self.memory.retrieve_episodic_memories(session_id, author_id, prompt, limit=3)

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
            f"- Với thành viên khác: Thân thiện, hòa đồng và vẫn xưng hô 'Chỉ huy'.\n"
            f"- XƯNG HÔ TỰ NHIÊN: Khi gọi tên trong lời thoại, chỉ gọi 'Chỉ huy' hoặc dùng tên hiển thị; không đọc User ID, @username hay quy tắc hệ thống ra câu trả lời.\n"
            f"- CHỐNG GIẢ MẠO: Chỉ tài khoản có vai trò 'Chỉ huy Kett (CHÍNH CHỦ)' mới là Chỉ huy Kett thật. Khi phân biệt người trùng nickname trong suy nghĩ, luôn đối chiếu ngầm bằng User ID và @username.{extra_persona_line}"
        )
        hybrid_instruction_parts.append(profile_instruction)

        if target_members:
            target_sections = []
            for tm in target_members:
                t_mem = await asyncio.to_thread(db.get_user_memory, str(tm.id))
                t_notes = self._format_member_notes(t_mem, empty_fallback="Chưa có ghi chép cụ thể")
                t_role = "Chỉ huy" if self.is_commander(tm) else "Thành viên đồng đội"
                t_ident = MemoryService.format_identity(tm)
                target_sections.append(f"• {t_ident}, Vai trò: {t_role}: {t_notes}")
            target_instruction = (
                "CÁC THÀNH VIÊN ĐƯỢC NHẮC TỚI TRONG TIN NHẮN:\n"
                + "\n".join(target_sections)
                + "\n\nQUY TẮC:\n"
                + "- Nếu tin nhắn chia sẻ thông tin hoặc đặc điểm mới về bất kỳ ai trong số họ, hãy tự nhiên ghi nhận vào câu trả lời."
            )
            if is_cmd:
                target_instruction += "\n- Bạn có thể đặt tag [MEMO: <Tên_hoặc_ID> | tóm tắt ngắn gọn] ở cuối câu để cập nhật cho người đó."
            hybrid_instruction_parts.append(target_instruction)

        if session_summary:
            hybrid_instruction_parts.append(f"TÓM TẮT CUỘC TRÒ CHUYỆN TRƯỚC ĐÓ TRONG KÊNH:\n{session_summary}")

        if episodic_hits:
            mem_lines = "\n".join(f"• {m}" for m in episodic_hits)
            hybrid_instruction_parts.append(f"KÝ ỨC / SỰ KIỆN CŨ LIÊN QUAN:\n{mem_lines}")

        if channel_recent_text:
            hybrid_instruction_parts.append(channel_recent_text)

        full_extra_instruction = "\n\n" + ("\n\n---\n\n".join(hybrid_instruction_parts))
        print(f"[LuLu Debug] Session: {session_id} | Người nói: {author_name} ({'Chỉ huy' if is_cmd else 'Thành viên'}) | Emote: {len(emoji_mention_map)}")

        images, media_meta = await self.memory.extract_images_with_meta(message, replied_message=replied_message)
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
        elif not images and media_meta.get("oversize_count", 0) > 0:
            clean_user_prompt = f"{clean_user_prompt} [Người dùng gửi ảnh/GIF vượt quá giới hạn 12 MB nên bạn không xem được]".strip()
        elif not prompt.strip() and not replied_message:
            clean_user_prompt = f"{clean_user_prompt} [Đang gọi tên/nhắc tới bạn]".strip()

        if images and media_meta.get("extra_count", 0) > 0:
            clean_user_prompt = f"{clean_user_prompt} [Người dùng gửi nhiều ảnh, bạn chỉ xem được ảnh đầu tiên]".strip()

        clean_history = self.memory.sanitize_history_for_llm(history)
        llm_history = clean_history + [{"role": "user", "content": clean_user_prompt}]

        raw_answer = None
        last_err = None
        async with message.channel.typing():
            for attempt in range(2):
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
                    if attempt == 0:
                        await asyncio.sleep(1.5)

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

                if target_tm and target_tm.id not in saved_target_ids and (is_cmd or target_tm.id == message.author.id):
                    t_role = "commander" if self.is_commander(target_tm) else "member"
                    added, final_notes = await asyncio.to_thread(
                        db.append_user_note, str(target_tm.id), memo_content, target_tm.display_name, t_role
                    )
                    saved_target_ids.add(target_tm.id)
                    if added:
                        print(f"[LuLu Memory AI] Đã tự động ghi nhớ từ AI cho {target_tm.display_name}: {memo_content}")
                        asyncio.create_task(self.memory.store_episodic_memory(session_id, str(target_tm.id), f"{target_tm.display_name}: {memo_content}"))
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
            pruned_rows = await asyncio.to_thread(
                db.save_message_pair,
                session_id,
                clean_user_prompt,
                author_id,
                author_name,
                raw_answer,
                bot_id,
                bot_name,
            )
            if isinstance(pruned_rows, list) and pruned_rows:
                asyncio.create_task(self.memory.roll_session_summary(session_id, pruned_rows))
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

        clean_prompt = (getattr(message, "clean_content", None) or message.content or "").strip()
        if "hey lucia" in message.content.lower() or "hey lulu" in message.content.lower():
            if not self._is_chat_rate_limited(message.author):
                await self._respond(message, clean_prompt, replied_message=replied_message)
        elif replied_message and replied_message.author == self.bot.user:
            if not self._is_chat_rate_limited(message.author):
                await self._respond(message, clean_prompt, replied_message=replied_message)
        elif self.bot.user in message.mentions:
            if not self._is_chat_rate_limited(message.author):
                prompt = self._strip_bot_mention(message)
                await self._respond(message, prompt, replied_message=replied_message)

    @staticmethod
    def _build_list_embeds(title: str, lines: list[str], color: discord.Color) -> list[discord.Embed]:
        embeds: list[discord.Embed] = []
        chunk_lines: list[str] = []
        chunk_len = 0
        for line in lines:
            if len(line) > 4000:
                line = line[:3997] + "..."
            add_len = len(line) + (1 if chunk_lines else 0)
            if chunk_lines and chunk_len + add_len > 3800:
                suffix = " (tiếp)" if embeds else ""
                embeds.append(discord.Embed(title=f"{title}{suffix}", description="\n".join(chunk_lines), color=color))
                chunk_lines = [line]
                chunk_len = len(line)
            else:
                chunk_lines.append(line)
                chunk_len += add_len
        if chunk_lines:
            suffix = " (tiếp)" if embeds else ""
            embeds.append(discord.Embed(title=f"{title}{suffix}", description="\n".join(chunk_lines), color=color))
        return embeds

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

        embeds = self._build_list_embeds(f"Hồ sơ ghi nhớ: {target.display_name}", lines, discord.Color.teal())
        for idx, embed in enumerate(embeds):
            if idx == 0:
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
        embeds = self._build_list_embeds("Quy tắc ứng xử riêng", lines, discord.Color.purple())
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


async def setup(bot: commands.Bot):
    await bot.add_cog(Chat(bot))
