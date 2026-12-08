from datetime import timedelta
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "bot"))

import discord
from cogs.moderation import (
    Moderation,
    _compile_word_pattern,
    _extract_emote_targets,
    _format_batch_reply,
    _parse_gif_url,
)


class ModerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.bot.user = MagicMock(id=999, display_name="LuLu")
        self.bot.user.display_avatar.url = "https://example.com/avatar.png"
        self.cog = Moderation(self.bot)
        self.cog._filter_cache[100] = {
            "word_patterns": [("ngu", _compile_word_pattern("ngu"))],
            "emote_ids": {"111222333444555666"},
            "emote_names": {"toxic"},
            "unicode_emotes": [("☠", "☠️")],
            "sticker_ids": {"777888999"},
            "sticker_names": {"bad sticker"},
            "gif_keys": {"tenor:123456789", "giphy:xyz987ABC", "file:42000:bad.gif"},
            "gif_names": {"banned.gif"},
            "max_warnings": 3,
            "mute_minutes": 10,
            "spam_limit": 3,
            "spam_window": 5,
            "block_invites": True,
        }

    def _make_member(self, uid=555, admin=False, is_bot=False):
        m = MagicMock(spec=discord.Member)
        m.id = uid
        m.name = f"user_{uid}"
        m.display_name = f"User {uid}"
        m.mention = f"<@{uid}>"
        m.bot = is_bot
        m.guild = MagicMock(id=100, owner_id=1)
        m.guild_permissions = MagicMock(administrator=admin, ban_members=admin)
        m.timeout = AsyncMock()
        return m

    def _make_msg(self, content="", stickers=None, atts=None, snap_content="", author=None):
        msg = MagicMock()
        msg.guild = MagicMock(id=100, owner_id=1)
        msg.channel = MagicMock()
        msg.channel.send = AsyncMock()
        msg.delete = AsyncMock()
        msg.author = author or self._make_member()
        msg.content = content
        msg.stickers = stickers or []
        msg.attachments = atts or []
        msg.embeds = []
        msg.reference = None
        if snap_content:
            msg.message_snapshots = [
                SimpleNamespace(content=snap_content, stickers=[], attachments=[], embeds=[])
            ]
        else:
            msg.message_snapshots = []
        return msg

    async def test_word_boundary_and_deobfuscation(self):
        self.assertIsNone(await self.cog.find_violation(self._make_msg("Xin chào mọi người")))
        self.assertIsNotNone(await self.cog.find_violation(self._make_msg("đồ ngu")))
        self.assertIsNotNone(await self.cog.find_violation(self._make_msg("n.g.u quá")))
        self.assertIsNotNone(await self.cog.find_violation(self._make_msg("ng\u200bu")))

    async def test_invite_blocker_and_forward(self):
        self.assertIsNotNone(await self.cog.find_violation(self._make_msg("vào discord.gg/abc123 đi")))
        self.assertIsNotNone(await self.cog.find_violation(self._make_msg(snap_content="https://tenor.com/view/a-123456789")))

    async def test_spam_burst_detection(self):
        msg = self._make_msg("hello")
        with patch("moderation.engine.time.monotonic", side_effect=[10.0, 10.5, 11.0]):
            self.assertIsNone(await self.cog._check_spam_burst(msg))
            self.assertIsNone(await self.cog._check_spam_burst(msg))
            self.assertIn("Spam", await self.cog._check_spam_burst(msg))

    async def test_warn_to_mute_plain_text(self):
        with patch("cogs.moderation.db.add_warning", side_effect=[1, 3]), \
             patch("cogs.moderation.db.clear_active_warnings", return_value=3):
            m1 = self._make_msg("ngu")
            await self.cog._handle_violation(m1, "word")
            m1.channel.send.assert_awaited_once_with("Chỉ huy <@555>, đừng có gửi mấy cái biến thái như thế nữa!")

            m3 = self._make_msg("ngu")
            await self.cog._handle_violation(m3, "word")
            m3.author.timeout.assert_awaited_once_with(timedelta(minutes=10), reason="Đạt giới hạn 3 lần cảnh cáo (word)")
            m3.channel.send.assert_awaited_once_with("Em đã khóa mõm chỉ huy <@555> trong 10 phút")

    async def test_batch_emote_and_gif_parsers(self):
        emotes = _extract_emote_targets("<:a:11111111111111111><a:b:22222222222222222> 🤡💀☠️")
        self.assertEqual(
            [v for v, _ in emotes],
            ["id:11111111111111111", "id:22222222222222222", "unicode:🤡", "unicode:💀", "unicode:☠"],
        )
        self.assertEqual(_parse_gif_url("https://tenor.com/view/cat-123456789?hh=200")[0], "tenor:123456789")
        self.assertEqual(_parse_gif_url("https://media.giphy.com/media/v1.Y2lkPTc5MGI/xyz/giphy.gif")[0], "giphy:xyz")
        self.assertEqual(len(_format_batch_reply(["x" * 2100])), 1903)

    async def test_reaction_moderation(self):
        guild = MagicMock(spec=discord.Guild, id=100, owner_id=1)
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        partial_msg = MagicMock()
        partial_msg.remove_reaction = AsyncMock()
        channel.get_partial_message.return_value = partial_msg
        self.bot.get_guild.return_value = guild
        self.bot.get_channel.return_value = channel

        member = self._make_member()
        payload = MagicMock(
            spec=discord.RawReactionActionEvent,
            guild_id=100,
            channel_id=200,
            message_id=300,
            user_id=555,
            member=member,
            emoji=discord.PartialEmoji(name="bad", id=111222333444555666),
        )
        with patch("cogs.moderation.db.add_warning", return_value=1):
            await self.cog.on_raw_reaction_add(payload)
            partial_msg.remove_reaction.assert_awaited_once()
            channel.send.assert_awaited_once_with(
                "Chỉ huy <@555>, đừng có dùng mấy cái emoji biến thái đó để react tin nhắn nữa!"
            )

    async def test_mod_help_embed_contains_current_commands(self):
        ctx = MagicMock()
        ctx.reply = AsyncMock()
        await self.cog.mod_help.callback(self.cog, ctx)
        ctx.reply.assert_awaited_once()
        embed = ctx.reply.call_args.kwargs["embed"]
        self.assertLessEqual(len(embed), 6000)
        for field in embed.fields:
            self.assertLessEqual(len(field.value), 1024)
        all_text = "\n".join(f.value for f in embed.fields)
        for cmd in ("!banword", "!banemote", "!bansticker", "!bangif", "!banlist", "!antispam", "!blockinvites", "!modlog", "!purge", "!modhelp", "!memo", "!persona", "!clear"):
            self.assertIn(cmd, all_text)
        self.assertNotIn("!ask", all_text)
        self.assertEqual(embed.footer.text, "Hỗ trợ cả !lệnh và /lệnh")

    async def test_mention_is_not_command_prefix(self):
        from main import CustomBot
        from config import BotConfig

        cfg = BotConfig(
            discord_token="t",
            database_url="postgresql://x",
            llm_api_key="k",
            system_prompt="",
            commander_id=1,
            emoji_guild_id=None,
        )
        bot = CustomBot("!", help_command=None, config=cfg, web_client=MagicMock(), initial_extentions=[], intents=discord.Intents.default())
        self.assertEqual(bot.command_prefix, "!")
        self.assertIsNone(bot.help_command)
        await bot.close()

    async def test_evaluate_message_caches_verdict_and_cleans_spam_tracker(self):
        with patch("moderation.engine.time.monotonic", side_effect=[10.0, 10.0, 10.1, 10.5, 10.5, 11.0, 11.0, 11.1]):
            m1 = self._make_msg("hello 1")
            m1.id = 1001
            self.assertIsNone(await self.cog.check_message_violation(m1))
            self.assertIsNone(await self.cog.check_message_violation(m1))

            m2 = self._make_msg("hello 2")
            m2.id = 1002
            self.assertIsNone(await self.cog.check_message_violation(m2))

            m3 = self._make_msg("hello 3")
            m3.id = 1003
            res = await self.cog.check_message_violation(m3)
            self.assertIn("Spam", res)
            self.assertIn("Spam", await self.cog.check_message_violation(m3))

        self.cog.engine.spam_tracker[(999, 888)] = self.cog.engine.spam_tracker.get((999, 888), __import__("collections").deque([1.0]))
        self.cog.engine._prune_spam_tracker(now=500.0, max_idle=60.0)
        self.assertNotIn((999, 888), self.cog.engine.spam_tracker)

    async def test_warn_messages_and_mod_log(self):
        target = self._make_member(uid=777)
        self.assertIn("spam", self.cog.engine.build_warn_message(target, "Spam tin nhắn liên tục (3 tin trong 5 giây)").lower())
        self.assertIn("link mời", self.cog.engine.build_warn_message(target, "Gửi link mời Discord không được phép").lower())
        self.assertIn("biến thái", self.cog.engine.build_warn_message(target, "word").lower())

        log_channel = MagicMock(id=888, mention="<#888>")
        log_channel.send = AsyncMock()
        guild = MagicMock(id=100, owner_id=1)
        guild.get_channel = MagicMock(return_value=log_channel)
        channel = MagicMock(mention="<#200>")
        channel.send = AsyncMock()
        self.cog._filter_cache[100]["mod_log_channel_id"] = "888"

        with patch("cogs.moderation.db.add_warning", return_value=1):
            await self.cog.engine.record_warn_and_punish(guild, channel, target, "Gửi link mời Discord không được phép")
            channel.send.assert_awaited_once_with("Chỉ huy <@777>, không được gửi link mời Discord ở đây đâu ạ!")
            log_channel.send.assert_awaited_once()
            log_embed = log_channel.send.call_args.kwargs["embed"]
            self.assertEqual(log_embed.title, "Nhật ký kiểm duyệt")

        ctx = MagicMock(guild=guild, author=self._make_member(uid=1, admin=True), interaction=None)
        ctx.reply = AsyncMock()
        with patch("cogs.moderation.db.set_guild_mod_log_channel") as mock_set_log:
            await self.cog.set_mod_log.callback(self.cog, ctx, "<#888>")
            mock_set_log.assert_called_once_with("100", "888")

    async def test_mixins_register_all_hybrid_and_tree_commands(self):
        from main import CustomBot
        from config import BotConfig
        from cogs.chat import Chat

        cfg = BotConfig(
            discord_token="t",
            database_url="postgresql://x",
            llm_api_key="k",
            system_prompt="",
            commander_id=1,
            emoji_guild_id=None,
        )
        bot = CustomBot("!", help_command=None, config=cfg, web_client=MagicMock(), initial_extentions=[], intents=discord.Intents.default())
        with patch("data.db.init_db"):
            await bot.add_cog(Moderation(bot))
            await bot.add_cog(Chat(bot))
        prefix_names = {c.name for c in bot.commands}
        tree_names = {c.name for c in bot.tree.get_commands()}
        expected = {
            "banword", "unbanword", "banemote", "unbanemote", "bansticker", "unbansticker",
            "bangif", "unbangif", "banlist", "warn", "warns", "clearwarn", "maxwarn",
            "mutetime", "mute", "unmute", "ban", "unban", "purge", "antispam",
            "blockinvites", "modlog", "modhelp", "memo", "persona", "clear", "autoreply",
        }
        self.assertTrue(expected.issubset(prefix_names))
        self.assertTrue(expected.issubset(tree_names))
        await bot.close()

    async def test_moderation_rule_pipeline_extensibility(self):
        from moderation import DEFAULT_MESSAGE_RULES, ModerationEngine

        class CustomFlagRule:
            def check(self, payload, rules):
                if "secret-banned" in payload.combined_content:
                    return "Vi phạm rule mở rộng"
                return None

        engine = ModerationEngine(self.bot, message_rules=DEFAULT_MESSAGE_RULES + (CustomFlagRule(),))
        engine.filter_cache[100] = {
            "word_patterns": [],
            "emote_ids": set(),
            "emote_names": set(),
            "unicode_emotes": [],
            "sticker_ids": set(),
            "sticker_names": set(),
            "gif_keys": set(),
            "gif_names": set(),
            "max_warnings": 3,
            "mute_minutes": 10,
            "spam_limit": 0,
            "spam_window": 5,
            "block_invites": False,
            "mod_log_channel_id": "",
        }
        flagged = self._make_msg("nội dung chứa secret-banned nè")
        clean = self._make_msg("nội dung bình thường")
        self.assertEqual(await engine.find_violation(flagged), "Vi phạm rule mở rộng")
        self.assertIsNone(await engine.find_violation(clean))


if __name__ == "__main__":
    unittest.main()
