import asyncio
import logging 
import logging.handlers
from dotenv import load_dotenv
import os

from typing import List, Optional

import discord
from discord.ext import commands
from aiohttp import ClientSession

import server

load_dotenv()
token = os.getenv('TOKEN')

class CustomBot(commands.Bot):
    def __init__(
            self,
            *args,
            initial_extentions: List[str],
            web_client: ClientSession,
            testing_guild_id: Optional[int] = None,
            **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.initial_extentions = initial_extentions
        self.web_client = web_client
        self.testitng_guild_id = testing_guild_id

    async def setup_hook(self) -> None:
        for extentions in self.initial_extentions:
            await self.load_extension(extentions)
        if self.testitng_guild_id:
            guild = discord.Object(self.testitng_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            try:
                await self.tree.sync()
            except Exception as e:
                print(f"[LuLu Warning] Không thể đồng bộ Slash Commands: {e}")

    async def on_ready(self) -> None:
        activity = discord.CustomActivity(name="𝑻𝒉𝒊𝒔 𝒊𝒔 𝑳𝒖𝒄𝒊𝒂, 𝒕𝒉𝒆 𝑮𝒓𝒂𝒚 𝑹𝒂𝒗𝒆𝒏 𝑪𝒂𝒑𝒕𝒂𝒊𝒏.")
        await self.change_presence(status=discord.Status.online, activity=activity)
        print(f"LuLu đã sẵn sàng: {self.user} (ID: {self.user.id})")

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.reply(f"Thiếu tham số `{error.param.name}`. Vui lòng kiểm tra lại cú pháp lệnh nhé ạ.")
            return
        if isinstance(error, commands.MemberNotFound):
            await ctx.reply("Không tìm thấy thành viên được nhắc tới trong máy chủ này ạ.")
            return
        if isinstance(error, commands.BadArgument):
            await ctx.reply("Tham số nhập vào chưa đúng định dạng ạ.")
            return
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("Bạn không đủ quyền để thực hiện lệnh này ạ.")
            return
        print(f"[LuLu Command Error] {ctx.command}: {error}")

async def main():
    logger = logging.getLogger('discord')
    logger.setLevel(logging.INFO)

    handler = logging.handlers.RotatingFileHandler(
        filename='discord.log',
        encoding='utf-8',
        maxBytes=32*1024*1024,
        backupCount=5
    )

    dt_fmt = '%Y-%m-%d %H:%M:%S'    
    formatter = logging.Formatter('[{asctime}] [{levelname:<8}] {name}: {message}', dt_fmt, style='{')
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    async with ClientSession() as our_client:
        exts = ['cogs.moderation', 'cogs.chat']
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        async with CustomBot(
            commands.when_mentioned_or("!"),
            web_client=our_client,
            initial_extentions=exts,
            intents=intents,
        ) as bot:
            await bot.start(token)

server.keep_alive()
asyncio.run(main())