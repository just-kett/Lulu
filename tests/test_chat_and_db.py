import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "bot"))

import discord
from chat.memory import MAX_IMAGE_BYTES, MemoryService
from cogs.chat import Chat, _split_discord_message
from data import db
from gemini.serv import _to_contents, ask_llm
import server


class ChatAndDbTests(unittest.IsolatedAsyncioTestCase):
    def test_split_long_discord_message(self):
        long_text = ("xin chào chỉ huy " * 200).strip()
        chunks = _split_discord_message(long_text, limit=1950)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 1950 for c in chunks))

    def test_to_contents_merges_roles(self):
        contents = _to_contents([
            {"role": "user", "content": "a"},
            {"role": "user", "content": "b"},
            {"role": "remi", "content": "c"},
            {"role": "model", "content": "d"},
        ])
        self.assertEqual([c.role for c in contents], ["user", "model"])
        self.assertEqual(contents[0].parts[0].text, "a\nb")
        self.assertEqual(contents[1].parts[0].text, "c\nd")

    def test_ask_llm_attaches_images(self):
        mock_output = MagicMock(text="Đây là mèo ạ!")
        with patch("gemini.serv.client.models.generate_content", return_value=mock_output) as mock_gen:
            ans = ask_llm(
                prompt="con gì đây",
                history=[{"role": "user", "content": "con gì đây"}],
                images=[(b"pngbytes", "image/png")],
            )
            self.assertEqual(ans, "Đây là mèo ạ!")
            sent_contents = mock_gen.call_args.kwargs["contents"]
            self.assertEqual(len(sent_contents[-1].parts), 2)

    async def test_extract_images_single_12mb_limit(self):
        self.assertEqual(MAX_IMAGE_BYTES, 12 * 1024 * 1024)
        mem = MemoryService(MagicMock(web_client=None))
        too_big = MagicMock(content_type="image/png", filename="big.png", size=13 * 1024 * 1024, read=AsyncMock(return_value=b"x"))
        ok_one = MagicMock(content_type="image/png", filename="ok1.png", size=11 * 1024 * 1024, read=AsyncMock(return_value=b"img1"))
        ok_two = MagicMock(content_type="image/jpeg", filename="ok2.jpg", size=1024, read=AsyncMock(return_value=b"img2"))
        msg = MagicMock(attachments=[too_big, ok_one, ok_two], stickers=[], embeds=[], content="")
        imgs = await mem.extract_images(msg)
        self.assertEqual(imgs, [(b"img1", "image/png")])

    async def test_extract_images_sticker_and_gif_embed(self):
        mem = MemoryService(MagicMock(web_client=None))

        png_sticker = SimpleNamespace(format=discord.StickerFormatType.png, name="Happy", read=AsyncMock(return_value=b"stk"))
        lottie_sticker = SimpleNamespace(format=discord.StickerFormatType.lottie, name="Wumpus", read=AsyncMock(return_value=b"{}"))

        msg_png_stk = MagicMock(attachments=[], stickers=[png_sticker], embeds=[], content="")
        self.assertEqual(await mem.extract_images(msg_png_stk), [(b"stk", "image/png")])

        msg_lottie = MagicMock(attachments=[], stickers=[lottie_sticker], embeds=[], content="")
        self.assertEqual(await mem.extract_images(msg_lottie), [])
        self.assertEqual(mem.extract_sticker_labels(msg_lottie), ["Wumpus"])

        gif_embed = SimpleNamespace(image=None, thumbnail=SimpleNamespace(url="https://media.tenor.com/abc/cat.gif"))
        msg_gif = MagicMock(attachments=[], stickers=[], embeds=[gif_embed], content="https://tenor.com/view/cat-1")
        with patch.object(mem, "_fetch_image_from_url", new_callable=AsyncMock, return_value=(b"GIF89a", "image/gif")) as mock_fetch:
            imgs = await mem.extract_images(msg_gif)
            mock_fetch.assert_awaited_once_with("https://media.tenor.com/abc/cat.gif")
            self.assertEqual(imgs, [(b"GIF89a", "image/gif")])

    def test_db_pool_and_note_removal(self):
        fake_conn = MagicMock()
        fake_conn.closed = False
        fake_conn.broken = False
        fake_conn.transaction.return_value.__enter__ = MagicMock()
        fake_conn.transaction.return_value.__exit__ = MagicMock(return_value=False)
        fake_conn.execute.return_value.fetchone.return_value = ("thích trà | ghét ồn | hay thức khuya",)

        with patch("data.db.psycopg.connect", return_value=fake_conn):
            ok, removed = db.remove_user_note_at("555", 2)
            self.assertTrue(ok)
            self.assertEqual(removed, "ghét ồn")
            update_args = fake_conn.execute.call_args_list[-1].args[1]
            self.assertEqual(update_args, ("thích trà | hay thức khuya", "555"))
            while not db._POOL.empty():
                db._POOL.get_nowait()

    def test_flask_health_endpoint(self):
        client = server.app.test_client()
        with patch.object(server.db, "health_check", return_value=True):
            res = client.get("/health")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.get_json(), {"status": "ok", "db": True})

    async def test_chat_ignores_other_bots_and_handles_clear_cooldown(self):
        bot = MagicMock()
        bot.user = MagicMock(id=999, name="LuLu", display_name="LuLu")
        bot.get_cog.return_value = None
        bot.get_context = AsyncMock(return_value=SimpleNamespace(valid=False))
        cog = Chat(bot)
        cog.commander_id = 100

        other_bot = MagicMock(spec=discord.Member, id=888, bot=True, name="Mee6", display_name="Mee6")
        bot_msg = MagicMock(author=other_bot, content="hey lulu", guild=MagicMock(id=1), reference=None, mentions=[])
        with patch.object(cog, "_respond", new_callable=AsyncMock) as mock_resp:
            await cog.on_message(bot_msg)
            mock_resp.assert_not_awaited()

        member = MagicMock(spec=discord.Member, id=555, bot=False, name="alice", display_name="Alice", mention="<@555>")
        cmd = MagicMock(spec=discord.Member, id=100, bot=False, name="kett", display_name="Kett", mention="<@100>")
        ctx = MagicMock(guild=MagicMock(id=1, members=[cmd, member]), channel=MagicMock(id=200), author=member, interaction=None)
        ctx.message = MagicMock(guild=ctx.guild, channel=ctx.channel, author=member, mentions=[])
        ctx.reply = AsyncMock(return_value=MagicMock(id=777))

        fake_now = [1000.0]
        with patch("chat.approval.time.monotonic", side_effect=lambda: fake_now[0]), \
             patch("chat.approval.db.clear_history") as mock_ch, \
             patch("chat.approval.db.reset_user_memory") as mock_rm:
            await cog.clear_data.callback(cog, ctx)
            reply_msg = MagicMock(guild=ctx.guild, author=cmd, content="đồng ý", reference=SimpleNamespace(message_id=777), reply=AsyncMock())
            await cog.on_message(reply_msg)
            mock_ch.assert_called_once_with("channel_200", "555")
            mock_rm.assert_called_once_with("555")

            fake_now[0] = 1100.0
            ctx.reply.reset_mock()
            await cog.clear_data.callback(cog, ctx)
            self.assertIn("phút", ctx.reply.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
