from data.repositories.base import BaseRepository


class ModerationRepository(BaseRepository):
    """Quản lý danh sách nội dung cấm, cảnh cáo và cấu hình quản trị theo server."""

    def add_banned_item(
        self,
        guild_id: str,
        item_type: str,
        item_value: str,
        display_label: str = "",
        created_by: str = "",
    ) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO banned_items (guild_id, item_type, item_value, display_label, created_by)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (guild_id, item_type, item_value) DO NOTHING
                """,
                (guild_id, item_type, item_value, display_label or item_value, created_by),
            )
            return cur.rowcount > 0

    def remove_banned_item(self, guild_id: str, item_type: str, item_value: str) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute(
                """
                DELETE FROM banned_items
                WHERE guild_id = %s AND item_type = %s AND item_value = %s
                """,
                (guild_id, item_type, item_value),
            )
            return cur.rowcount > 0

    def list_banned_items(self, guild_id: str, item_type: str | None = None) -> list[dict]:
        with self.pool.connection() as conn:
            if item_type:
                rows = conn.execute(
                    """
                    SELECT item_type, item_value, display_label, created_by, created_at
                    FROM banned_items
                    WHERE guild_id = %s AND item_type = %s
                    ORDER BY id ASC
                    """,
                    (guild_id, item_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT item_type, item_value, display_label, created_by, created_at
                    FROM banned_items
                    WHERE guild_id = %s
                    ORDER BY item_type ASC, id ASC
                    """,
                    (guild_id,),
                ).fetchall()
        return [
            {
                "item_type": r[0],
                "item_value": r[1],
                "display_label": r[2],
                "created_by": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]

    def add_warning(self, guild_id: str, user_id: str, reason: str, issued_by: str = "auto") -> int:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO user_warnings (guild_id, user_id, reason, issued_by, active)
                VALUES (%s, %s, %s, %s, TRUE)
                """,
                (guild_id, user_id, reason, issued_by),
            )
            row = conn.execute(
                """
                SELECT COUNT(*) FROM user_warnings
                WHERE guild_id = %s AND user_id = %s AND active = TRUE
                """,
                (guild_id, user_id),
            ).fetchone()
        return int(row[0]) if row else 1

    def get_active_warnings(self, guild_id: str, user_id: str) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, reason, issued_by, created_at
                FROM user_warnings
                WHERE guild_id = %s AND user_id = %s AND active = TRUE
                ORDER BY id ASC
                """,
                (guild_id, user_id),
            ).fetchall()
        return [
            {"id": r[0], "reason": r[1], "issued_by": r[2], "created_at": r[3]}
            for r in rows
        ]

    def clear_active_warnings(self, guild_id: str, user_id: str) -> int:
        with self.pool.connection() as conn:
            cur = conn.execute(
                """
                UPDATE user_warnings
                SET active = FALSE
                WHERE guild_id = %s AND user_id = %s AND active = TRUE
                """,
                (guild_id, user_id),
            )
            return cur.rowcount

    def get_settings(self, guild_id: str) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT max_warnings, mute_minutes, spam_limit, spam_window, block_invites, mod_log_channel_id
                FROM guild_mod_settings
                WHERE guild_id = %s
                """,
                (guild_id,),
            ).fetchone()
        if not row:
            return {
                "max_warnings": 3,
                "mute_minutes": 10,
                "spam_limit": 6,
                "spam_window": 5,
                "block_invites": False,
                "mod_log_channel_id": "",
            }
        return {
            "max_warnings": int(row[0]) if row[0] and row[0] >= 1 else 3,
            "mute_minutes": int(row[1]) if row[1] and row[1] >= 1 else 10,
            "spam_limit": int(row[2]) if row[2] is not None else 6,
            "spam_window": int(row[3]) if row[3] and row[3] >= 1 else 5,
            "block_invites": bool(row[4]),
            "mod_log_channel_id": row[5] or "",
        }

    def set_max_warnings(self, guild_id: str, max_warnings: int) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO guild_mod_settings (guild_id, max_warnings, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (guild_id) DO UPDATE SET
                    max_warnings = EXCLUDED.max_warnings,
                    updated_at = now()
                """,
                (guild_id, max(1, max_warnings)),
            )

    def set_mute_minutes(self, guild_id: str, mute_minutes: int) -> None:
        clamped = max(1, min(40320, mute_minutes))
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO guild_mod_settings (guild_id, mute_minutes, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (guild_id) DO UPDATE SET
                    mute_minutes = EXCLUDED.mute_minutes,
                    updated_at = now()
                """,
                (guild_id, clamped),
            )

    def set_antispam(self, guild_id: str, spam_limit: int, spam_window: int) -> None:
        clean_limit = max(0, min(50, spam_limit))
        clean_window = max(1, min(60, spam_window))
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO guild_mod_settings (guild_id, spam_limit, spam_window, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (guild_id) DO UPDATE SET
                    spam_limit = EXCLUDED.spam_limit,
                    spam_window = EXCLUDED.spam_window,
                    updated_at = now()
                """,
                (guild_id, clean_limit, clean_window),
            )

    def set_block_invites(self, guild_id: str, enabled: bool) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO guild_mod_settings (guild_id, block_invites, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (guild_id) DO UPDATE SET
                    block_invites = EXCLUDED.block_invites,
                    updated_at = now()
                """,
                (guild_id, enabled),
            )

    def set_mod_log_channel(self, guild_id: str, channel_id: str) -> None:
        clean_id = (channel_id or "").strip()
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO guild_mod_settings (guild_id, mod_log_channel_id, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (guild_id) DO UPDATE SET
                    mod_log_channel_id = EXCLUDED.mod_log_channel_id,
                    updated_at = now()
                """,
                (guild_id, clean_id),
            )
