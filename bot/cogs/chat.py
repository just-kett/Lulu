import asyncio
import random
import re
import time
import discord
from discord.ext import commands

from chat import ClearApprovalManager, MemoryService, PromptBuilder, split_discord_message
from cogs.base import BaseCog
from cogs.chat_commands import ChatCommandsMixin
from config import BotConfig
from data import db
from gemini.serv import LLMProvider, ask_llm

_split_discord_message = split_discord_message


class Chat(ChatCommandsMixin, BaseCog):
    """Cog hội thoại AI kết hợp trí nhớ 4 tầng, Vision đa phương thức và điều phối tin nhắn."""

    def __init__(
        self,
        bot: commands.Bot,
        llm: LLMProvider | None = None,
        memory: MemoryService | None = None,
    ):
        super().__init__(bot)
        resolved_llm = llm
        if resolved_llm is None and isinstance(bot, commands.Bot):
            resolved_llm = getattr(bot, "llm_provider", None)
        self.llm = resolved_llm
        self.memory = memory or MemoryService(bot, emoji_guild_id=self.emoji_guild_id, llm=resolved_llm)
        self.approvals = ClearApprovalManager(cooldown_seconds=3600, approval_ttl_seconds=300)
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._user_chat_cooldowns: dict[int, float] = {}
        self._chat_cooldown_seconds: float = 2.5
        bot_cfg = getattr(bot, "config", None)
        self._auto_reply_chance: float = bot_cfg.auto_reply_chance if isinstance(bot_cfg, BotConfig) else 0.08
        self._auto_reply_cooldown_seconds: float = (
            bot_cfg.auto_reply_cooldown_seconds if isinstance(bot_cfg, BotConfig) else 120.0
        )
        self._channel_auto_reply_chance: dict[int, float] = {}
        self._channel_auto_reply_cooldown: dict[int, float] = {}
        self._channel_last_auto_reply: dict[int, float] = {}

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

    @staticmethod
    def _format_member_notes(mem: dict | None, empty_fallback: str = "") -> str:
        return PromptBuilder.format_member_notes(mem, empty_fallback=empty_fallback)

    @staticmethod
    def _build_list_embeds(title: str, lines: list[str], color: discord.Color) -> list[discord.Embed]:
        return PromptBuilder.build_list_embeds(title, lines, color)

    def _strip_bot_mention(self, message: discord.Message) -> str:
        return PromptBuilder.strip_bot_mention(self.bot.user, message)

    async def cog_load(self):
        await asyncio.to_thread(db.init_db)

    def _mark_channel_active(self, channel_id: int | None) -> None:
        if not isinstance(channel_id, int):
            return
        now = time.monotonic()
        if len(self._channel_last_auto_reply) > 256:
            expired = [cid for cid, ts in self._channel_last_auto_reply.items() if now - ts >= 3600.0]
            for cid in expired:
                self._channel_last_auto_reply.pop(cid, None)
        self._channel_last_auto_reply[channel_id] = now

    def _should_auto_reply(self, message: discord.Message, clean_prompt: str) -> bool:
        if not message.guild:
            return False
        channel_id = getattr(message.channel, "id", None)
        if not isinstance(channel_id, int):
            return False

        chance = self._channel_auto_reply_chance.get(channel_id, self._auto_reply_chance)
        if chance <= 0.0:
            return False

        stripped = (clean_prompt or "").strip()
        if len(stripped) < 8:
            return False
        if stripped.startswith(("!", "/", ".", "?", "-", "$")):
            return False
        if stripped.startswith(("http://", "https://")) and " " not in stripped:
            return False

        user_lock = self._user_locks.get(message.author.id)
        if user_lock is not None and user_lock.locked():
            return False

        cooldown = self._channel_auto_reply_cooldown.get(channel_id, self._auto_reply_cooldown_seconds)
        now = time.monotonic()
        last = self._channel_last_auto_reply.get(channel_id)
        if last is not None and now < last + cooldown:
            return False

        if random.random() < chance:
            self._mark_channel_active(channel_id)
            return True
        return False

    async def _respond(
        self,
        message: discord.Message,
        prompt: str,
        replied_message: discord.Message | None = None,
        reply_ctx: commands.Context | None = None,
        spontaneous: bool = False,
    ):
        async with self._get_user_lock(message.author.id):
            await self._process_respond(
                message,
                prompt,
                replied_message=replied_message,
                reply_ctx=reply_ctx,
                spontaneous=spontaneous,
            )

    async def _extract_target_members(
        self,
        message: discord.Message,
        replied_message: discord.Message | None,
    ) -> tuple[list, list]:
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
        return explicit_mentions, target_members

    async def _record_auto_memories(
        self,
        session_id: str,
        message: discord.Message,
        prompt: str,
        is_cmd: bool,
        explicit_mentions: list,
        user_mem: dict,
    ) -> tuple[str, set]:
        author_id = str(message.author.id)
        author_name = message.author.display_name
        role_type = "commander" if is_cmd else "member"
        user_notes = PromptBuilder.format_member_notes(user_mem)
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
                user_notes = PromptBuilder.format_member_notes(user_mem)
                if added:
                    print(f"[LuLu Memory] Đã ghi nhớ thêm cho {author_name}: {new_fact}")
                    asyncio.create_task(self.memory.store_episodic_memory(session_id, author_id, f"{author_name}: {new_fact}"))
                    if len(final_notes) > 250 or final_notes.count('|') >= 4:
                        asyncio.create_task(self.memory.condense_user_memory(author_id, author_name, final_notes))

        return user_notes, saved_target_ids

    async def _save_ai_memos(
        self,
        session_id: str,
        message: discord.Message,
        is_cmd: bool,
        memo_matches: list[str],
        target_members: list,
        saved_target_ids: set,
    ) -> None:
        for ai_memo in memo_matches:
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

    async def _process_respond(
        self,
        message: discord.Message,
        prompt: str,
        replied_message: discord.Message | None = None,
        reply_ctx: commands.Context | None = None,
        spontaneous: bool = False,
    ):
        session_id = self.memory.get_session_id(message)
        author_id = str(message.author.id)
        author_name = message.author.display_name
        is_cmd = self.is_commander(message.author)
        formatted_prompt = self.memory.format_user_prompt(message.author, is_cmd, prompt)
        explicit_mentions, target_members = await self._extract_target_members(message, replied_message)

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

        user_notes, saved_target_ids = await self._record_auto_memories(
            session_id, message, prompt, is_cmd, explicit_mentions, user_mem
        )

        history = await asyncio.to_thread(db.load_history, session_id)
        history_user_texts = PromptBuilder.extract_history_user_texts(history)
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
        custom_rule = await asyncio.to_thread(db.get_persona_rule, "", author_id)

        profile_instruction = PromptBuilder.build_profile_instruction(
            author_name=author_name,
            author_username=getattr(message.author, "name", ""),
            author_id=author_id,
            is_cmd=is_cmd,
            user_notes=user_notes,
            custom_rule=custom_rule,
        )

        target_instruction = None
        if target_members:
            target_sections = []
            for tm in target_members:
                t_mem = await asyncio.to_thread(db.get_user_memory, str(tm.id))
                t_notes = PromptBuilder.format_member_notes(t_mem, empty_fallback="Chưa có ghi chép cụ thể")
                t_role = "Chỉ huy" if self.is_commander(tm) else "Thành viên đồng đội"
                t_ident = MemoryService.format_identity(tm)
                target_sections.append(f"• {t_ident}, Vai trò: {t_role}: {t_notes}")
            target_instruction = PromptBuilder.build_target_instruction(target_sections, is_cmd)

        full_extra_instruction = PromptBuilder.build_extra_instruction(
            emoji_instruction,
            profile_instruction,
            target_instruction,
            session_summary,
            episodic_hits,
            channel_recent_text,
            spontaneous=spontaneous,
        )
        print(f"[LuLu Debug] Session: {session_id} | Người nói: {author_name} ({'Chỉ huy' if is_cmd else 'Thành viên'}) | Emote: {len(emoji_mention_map)}")

        images, media_meta = await self.memory.extract_images_with_meta(message, replied_message=replied_message)
        msg_sticker_tag = self.memory.format_sticker_tag(message, has_visual=bool(images), is_reply=False)
        rep_sticker_tag = (
            self.memory.format_sticker_tag(replied_message, has_visual=bool(images), is_reply=True)
            if replied_message and not msg_sticker_tag
            else ""
        )
        clean_user_prompt = PromptBuilder.build_clean_user_prompt(
            formatted_prompt, prompt, replied_message, self.is_commander, images, media_meta, msg_sticker_tag, rep_sticker_tag
        )
        llm_history = self.memory.sanitize_history_for_llm(history) + [{"role": "user", "content": clean_user_prompt}]

        raw_answer = None
        last_err = None
        llm_ask = self.llm.ask if self.llm is not None else ask_llm
        async with message.channel.typing():
            for attempt in range(2):
                try:
                    raw_answer = await asyncio.to_thread(
                        llm_ask,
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
            if not spontaneous:
                err_msg = "Dạ xin lỗi Chỉ huy, kết nối tới hệ thống xử lý AI đang tạm gián đoạn, vui lòng thử lại sau một chút nhé ạ."
                await (reply_ctx.reply(err_msg) if reply_ctx else message.reply(err_msg))
            return

        print(f"[LuLu Debug] Raw answer từ AI: {repr(raw_answer)}")
        raw_answer, memo_matches, react_emoji = PromptBuilder.parse_ai_tags(raw_answer, emoji_lookup)
        if memo_matches:
            await self._save_ai_memos(session_id, message, is_cmd, memo_matches, target_members, saved_target_ids)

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
        elif not react_emoji and not spontaneous:
            await (reply_ctx.reply("Dạ?") if reply_ctx else message.reply("Dạ?"))

        if react_emoji:
            print(f"[LuLu Debug] Reaction sẽ thả: {repr(react_emoji)}")
            try:
                await message.add_reaction(react_emoji)
            except (discord.DiscordException, TypeError, ValueError) as e:
                print(f"[LuLu Warning] Lỗi khi thả reaction: {e}")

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
        channel_id = getattr(message.channel, "id", None)
        if "hey lucia" in message.content.lower() or "hey lulu" in message.content.lower():
            if not self._is_chat_rate_limited(message.author):
                self._mark_channel_active(channel_id)
                await self._respond(message, clean_prompt, replied_message=replied_message)
        elif replied_message and replied_message.author == self.bot.user:
            if not self._is_chat_rate_limited(message.author):
                self._mark_channel_active(channel_id)
                await self._respond(message, clean_prompt, replied_message=replied_message)
        elif self.bot.user in message.mentions:
            if not self._is_chat_rate_limited(message.author):
                prompt = self._strip_bot_mention(message)
                self._mark_channel_active(channel_id)
                await self._respond(message, prompt, replied_message=replied_message)
        elif self._should_auto_reply(message, clean_prompt):
            await self._respond(message, clean_prompt, replied_message=replied_message, spontaneous=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Chat(bot))
