import discord

from moderation.parsers import add_chunked_fields


def build_banlist_embeds(guild_name: str, items: list[dict], mod_cfg: dict) -> list[discord.Embed]:
    """Tạo một hoặc nhiều Embed hiển thị danh sách từ/emote/sticker/GIF cấm và cấu hình."""
    spam_str = f"{mod_cfg['spam_limit']} tin/{mod_cfg['spam_window']}s" if mod_cfg["spam_limit"] > 0 else "Tắt"
    invite_str = "Bật" if mod_cfg["block_invites"] else "Tắt"
    log_cid = mod_cfg.get("mod_log_channel_id") or ""
    log_str = f"<#{log_cid}>" if log_cid.isdigit() else "Tắt"

    words = [f"`{i['display_label']}`" for i in items if i["item_type"] == "word"]
    emotes = [i["display_label"] for i in items if i["item_type"] == "emote"]
    stickers = [f"`{i['display_label']}`" for i in items if i["item_type"] == "sticker"]
    gifs = [f"`{i['display_label']}`" for i in items if i["item_type"] == "gif"]

    embed = discord.Embed(
        title=f"Danh sách kiểm duyệt — {guild_name}",
        description=(
            f"Ngưỡng: **{mod_cfg['max_warnings']} lần** → Mute **{mod_cfg['mute_minutes']} phút** | "
            f"Anti-spam: **{spam_str}** | Chặn link mời: **{invite_str}** | Mod Log: {log_str}"
        ),
        color=discord.Color.blue(),
    )
    add_chunked_fields(embed, "Từ bị cấm", words)
    add_chunked_fields(embed, "Emote bị cấm", emotes)
    add_chunked_fields(embed, "Sticker bị cấm", stickers)
    add_chunked_fields(embed, "GIF bị cấm", gifs)

    if len(embed.fields) <= 25 and len(embed) <= 5800:
        return [embed]

    embeds_to_send: list[discord.Embed] = []
    base_embed = discord.Embed(title=embed.title, description=embed.description, color=discord.Color.blue())
    for f in embed.fields:
        if len(base_embed.fields) >= 20 or (len(base_embed) + len(f.name) + len(f.value)) > 5500:
            embeds_to_send.append(base_embed)
            base_embed = discord.Embed(title=f"{embed.title} (tiếp)", color=discord.Color.blue())
        base_embed.add_field(name=f.name, value=f.value, inline=False)
    if base_embed.fields:
        embeds_to_send.append(base_embed)
    return embeds_to_send


def build_warns_embed(display_name: str, warnings_list: list[dict], max_warn: int) -> discord.Embed:
    """Tạo Embed hiển thị lịch sử cảnh cáo đang hiệu lực của thành viên."""
    lines = [
        f"`#{idx}` {w['reason']} *({w['created_at'].strftime('%d/%m/%Y %H:%M')})*"
        for idx, w in enumerate(warnings_list[-10:], start=1)
    ]
    return discord.Embed(
        title=f"Hồ sơ cảnh cáo: {display_name} ({len(warnings_list)}/{max_warn})",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )


def build_mod_help_embed(bot_user) -> discord.Embed:
    """Tạo Embed hướng dẫn đầy đủ các lệnh quản trị, trí nhớ và AI của LuLu."""
    embed = discord.Embed(
        title="Bảng lệnh Quản trị & Trí nhớ LuLu",
        description="Tự động kiểm duyệt nội dung, cảnh cáo/Mute khi vượt ngưỡng và quản lý trí nhớ AI.",
        color=discord.Color.teal(),
    )
    if bot_user:
        embed.set_author(name=bot_user.display_name, icon_url=bot_user.display_avatar.url)

    embed.add_field(
        name="Bộ lọc nội dung cấm",
        value=(
            "`!banword` / `!unbanword <từ>` — Thêm, gỡ từ cấm\n"
            "`!banemote` / `!unbanemote [emote/reply]` — Thêm, gỡ nhiều emote cấm\n"
            "`!bansticker` / `!unbansticker [ID/tên/reply]` — Thêm, gỡ sticker cấm\n"
            "`!bangif` / `!unbangif [link/file/reply]` — Thêm, gỡ GIF cấm\n"
            "`!banlist` — Xem toàn bộ danh sách cấm và cấu hình"
        ),
        inline=False,
    )
    embed.add_field(
        name="Cảnh cáo & Tự động bảo vệ",
        value=(
            "`!warn @user [lý do]` — Cảnh cáo\n"
            "`!warns [@user]` — Xem cảnh cáo\n"
            "`!clearwarn @user` — Xóa cảnh cáo\n"
            "`!maxwarn [1-20]` — Ngưỡng tự Mute\n"
            "`!mutetime [1-40320]` — Thời gian Mute (phút)\n"
            "`!antispam [2-50] [1-60s] | off` — Chống spam\n"
            "`!blockinvites [on/off]` — Chặn link mời\n"
            "`!modlog [#kênh | off]` — Kênh nhật ký"
        ),
        inline=True,
    )
    embed.add_field(
        name="Xử lý thành viên & Kênh",
        value=(
            "`!mute @user [phút] [lý do]` — Mute\n"
            "`!unmute @user` — Gỡ Mute\n"
            "`!ban @user [lý do]` — Ban\n"
            "`!unban <ID>` — Gỡ Ban\n"
            "`!purge <1-100>` — Xóa tin nhắn\n"
            "`!modhelp` — Hiển thị bảng lệnh"
        ),
        inline=True,
    )
    embed.add_field(
        name="Rule cho thành viên",
        value=(
            "`!memo [view] [@user]` — Xem hồ sơ ghi nhớ\n"
            "`!memo add @user <nội dung>` | `del @user <số>` | `set @user <nội dung>` — Sửa ghi nhớ\n"
            "`!persona [list]` | `set <@user|ID> <quy tắc>` | `del <@user|ID>` — Quy tắc ứng xử theo User ID\n"
            "`!clear [@user | ID | all]` — Xóa lịch sử & ghi nhớ"
        ),
        inline=False,
    )
    embed.set_footer(text="Hỗ trợ cả !lệnh và /lệnh")
    return embed
