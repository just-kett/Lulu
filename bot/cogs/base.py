import discord
from discord.ext import commands

from config import BotConfig


class BaseCog(commands.Cog):
    """Lớp Cog cơ sở cung cấp kiểm tra vai trò và quyền hạn dùng chung."""

    def __init__(self, bot: commands.Bot, config: BotConfig | None = None):
        self.bot = bot
        self.config = config or BotConfig.from_env()
        self.commander_id = self.config.commander_id
        self.emoji_guild_id = self.config.emoji_guild_id

    def is_commander(self, author: discord.User | discord.Member) -> bool:
        """Xác định xem người dùng có phải là Chỉ huy Kett hay không."""
        if self.commander_id:
            return author.id == self.commander_id
        name_lower = author.name.lower()
        display_lower = author.display_name.lower()
        return "kett" in name_lower or "kett" in display_lower

    def is_admin(self, member: discord.User | discord.Member) -> bool:
        """Kiểm tra quyền quản trị: Chỉ huy Kett, chủ server, Administrator hoặc Ban Members."""
        if self.is_commander(member):
            return True
        if isinstance(member, discord.Member):
            if member.id == member.guild.owner_id:
                return True
            perms = member.guild_permissions
            return perms.administrator or perms.ban_members
        return False

    def is_exempt(self, member: discord.User | discord.Member) -> bool:
        """Miễn trừ kiểm duyệt tự động cho Bot, Chỉ huy Kett và Quản trị viên."""
        if member.bot:
            return True
        return self.is_admin(member)

    _is_commander = is_commander
    _is_admin = is_admin
    _is_exempt = is_exempt
