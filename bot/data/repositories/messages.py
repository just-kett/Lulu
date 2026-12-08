from data.pool import DatabasePool
from data.repositories.base import BaseRepository


class MessageRepository(BaseRepository):
    """Quản lý lịch sử hội thoại ngắn hạn theo session, TTL và tóm tắt phiên."""

    def __init__(
        self,
        pool: DatabasePool,
        max_messages: int = 36,
        ttl_hours: int = 24,
        prune_batch_size: int = 12,
    ):
        super().__init__(pool)
        self.max_messages = max_messages
        self.ttl_hours = ttl_hours
        self.prune_batch_size = max(1, prune_batch_size)

    def save_single(
        self,
        session_id: str,
        role: str,
        content: str,
        author_id: str | None = None,
        author_name: str | None = None,
        target_user_id: str | None = None,
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO messages (user_id, role, content, author_id, author_name, target_user_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (session_id, role, content, author_id, author_name, target_user_id),
            )
            self._prune(conn, session_id)

    def save_pair(
        self,
        session_id: str,
        user_content: str,
        user_author_id: str,
        user_author_name: str,
        model_content: str,
        bot_id: str = "bot",
        bot_name: str = "LuLu",
    ) -> list[dict]:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO messages (user_id, role, content, author_id, author_name, target_user_id)
                VALUES (%s, 'user', %s, %s, %s, %s),
                       (%s, 'model', %s, %s, %s, %s)
                """,
                (
                    session_id, user_content, user_author_id, user_author_name, user_author_id,
                    session_id, model_content, bot_id, bot_name, user_author_id,
                ),
            )
            return self._prune(conn, session_id)

    def _prune(self, conn, session_id: str) -> list[dict]:
        count_row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE user_id = %s",
            (session_id,),
        ).fetchone()
        total = count_row[0] if count_row and count_row[0] else 0
        if total < self.max_messages + self.prune_batch_size:
            return []

        rows = conn.execute(
            """
            SELECT role, content FROM messages
            WHERE user_id = %s
              AND id NOT IN (
                  SELECT id FROM messages
                  WHERE user_id = %s
                  ORDER BY id DESC
                  LIMIT %s
                )
            ORDER BY id ASC
            """,
            (session_id, session_id, self.max_messages),
        ).fetchall()
        if not rows:
            return []
        conn.execute(
            """
            DELETE FROM messages
            WHERE user_id = %s
              AND id NOT IN (
                  SELECT id FROM messages
                  WHERE user_id = %s
                  ORDER BY id DESC
                  LIMIT %s
                )
            """,
            (session_id, session_id, self.max_messages),
        )
        return [{"role": r[0], "content": r[1]} for r in rows]

    def get_session_summary(self, session_id: str) -> str:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT summary FROM channel_summaries WHERE session_id = %s",
                (session_id,),
            ).fetchone()
        return row[0] if row and row[0] else ""

    def set_session_summary(self, session_id: str, summary: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO channel_summaries (session_id, summary, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (session_id) DO UPDATE SET
                    summary = EXCLUDED.summary,
                    updated_at = now()
                """,
                (session_id, summary.strip()),
            )

    def load_history(self, session_id: str, max_age_hours: int | None = None) -> list[dict]:
        age = max_age_hours if max_age_hours is not None else self.ttl_hours
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM messages
                WHERE user_id = %s
                  AND created_at >= now() - (%s * interval '1 hour')
                ORDER BY id DESC
                LIMIT %s
                """,
                (session_id, age, self.max_messages),
            ).fetchall()

        history = [{"role": role, "content": content} for role, content in reversed(rows)]
        while history and history[0]["role"] != "user":
            history.pop(0)
        return history

    def clear_history(self, session_id: str, author_id: str | None = None) -> None:
        with self.pool.connection() as conn:
            if author_id:
                conn.execute(
                    """
                    DELETE FROM messages
                    WHERE user_id = %s AND (author_id = %s OR target_user_id = %s)
                    """,
                    (session_id, author_id, author_id),
                )
            else:
                conn.execute("DELETE FROM messages WHERE user_id = %s", (session_id,))
                conn.execute("DELETE FROM channel_summaries WHERE session_id = %s", (session_id,))
                conn.execute("DELETE FROM episodic_memories WHERE session_id = %s", (session_id,))
