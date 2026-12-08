import asyncio
import logging
import logging.handlers
from typing import List, Optional

from aiohttp import ClientSession
import discord
from discord.ext import commands

from config import BotConfig
from gemini.serv import GeminiService, LLMProvider
from server import WebServer


class CustomBot(commands.Bot):
    """Lớp Bot chính quản lý nạp Cogs, đồng bộ Slash Commands, trạng thái và lỗi lệnh."""

    def __init__(
        self,
        *args,
        config: BotConfig,
        initial_extentions: List[str],
        web_client: ClientSession,
        testing_guild_id: Optional[int] = None,
        llm_provider: Optional[LLMProvider] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.config = config
        self.initial_extentions = initial_extentions
        self.web_client = web_client
        self.testing_guild_id = testing_guild_id
        self.llm_provider = llm_provider

    async def setup_hook(self) -> None:
        self.tree.on_error = self.on_app_command_error
        for extension in self.initial_extentions:
            await self.load_extension(extension)
        if self.testing_guild_id:
            guild = discord.Object(self.testing_guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            try:
                await self.tree.sync()
            except Exception as e:
                print(f"[LuLu Warning] Không thể đồng bộ Slash Commands: {e}")

    async def on_ready(self) -> None:
        activity = discord.CustomActivity(name=self.config.default_status)
        await self.change_presence(status=discord.Status.online, activity=activity)
        print(f"LuLu đã sẵn sàng: {self.user} (ID: {self.user.id})")

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.CommandNotFound):
            return
        reply_kwargs = {"ephemeral": True} if isinstance(getattr(ctx, "interaction", None), discord.Interaction) else {}
        if isinstance(error, commands.RangeError):
            await ctx.reply(
                f"Giá trị phải nằm trong khoảng `{error.minimum}` đến `{error.maximum}` ạ.",
                **reply_kwargs,
            )
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.reply(
                f"Thiếu tham số `{error.param.name}`. Vui lòng kiểm tra lại cú pháp lệnh nhé ạ.",
                **reply_kwargs,
            )
            return
        if isinstance(error, commands.MemberNotFound):
            await ctx.reply("Không tìm thấy thành viên được nhắc tới trong máy chủ này ạ.", **reply_kwargs)
            return
        if isinstance(error, commands.BadArgument):
            await ctx.reply("Tham số nhập vào chưa đúng định dạng ạ.", **reply_kwargs)
            return
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("Bạn không đủ quyền để thực hiện lệnh này ạ.", **reply_kwargs)
            return
        print(f"[LuLu Command Error] {ctx.command}: {error}")

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, discord.app_commands.CommandOnCooldown):
            msg = f"Lệnh đang hồi chiêu, vui lòng chờ `{error.retry_after:.1f}` giây nữa nhé ạ."
        elif isinstance(error, discord.app_commands.MissingPermissions):
            msg = "Bạn không đủ quyền để thực hiện lệnh này ạ."
        elif isinstance(error, discord.app_commands.TransformerError):
            msg = "Tham số nhập vào chưa đúng định dạng ạ."
        elif isinstance(error, discord.app_commands.CheckFailure):
            msg = "Bạn không đủ điều kiện hoặc quyền hạn để dùng lệnh này ạ."
        else:
            print(f"[LuLu AppCommand Error] {getattr(interaction.command, 'name', '?')}: {error}")
            msg = "Đã có lỗi xảy ra khi xử lý lệnh Slash, vui lòng thử lại sau nhé ạ."

        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.DiscordException:
            pass


def _configure_logging() -> None:
    logger = logging.getLogger("discord")
    logger.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        filename="discord.log",
        encoding="utf-8",
        maxBytes=32 * 1024 * 1024,
        backupCount=5,
    )
    formatter = logging.Formatter("[{asctime}] [{levelname:<8}] {name}: {message}", "%Y-%m-%d %H:%M:%S", style="{")
    handler.setFormatter(formatter)
    logger.addHandler(handler)


async def main() -> None:
    _configure_logging()
    config = BotConfig.from_env()
    llm_provider = GeminiService(
        api_key=config.llm_api_key,
        system_prompt=config.system_prompt,
    )
    async with ClientSession() as our_client:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        async with CustomBot(
            "!",
            help_command=None,
            config=config,
            web_client=our_client,
            llm_provider=llm_provider,
            initial_extentions=["cogs.moderation", "cogs.chat"],
            intents=intents,
        ) as bot:
            await bot.start(config.discord_token)


if __name__ == "__main__":
    WebServer().start_background()
    asyncio.run(main())
