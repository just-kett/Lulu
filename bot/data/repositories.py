import json
import math

from data.pool import DatabasePool


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class BaseRepository:
    def __init__(self, pool: DatabasePool):
        self.pool = pool


class MessageRepository(BaseRepository):
    """Quản lý lịch sử hội thoại ngắn hạn theo session và TTL."""

    def __init__(self, pool: DatabasePool, max_messages: int = 36, ttl_hours: int = 24):
        super().__init__(pool)
        self.max_messages = max_messages
        self.ttl_hours = ttl_hours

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


class MemoryRepository(BaseRepository):
    """Quản lý hồ sơ ghi nhớ dài hạn, ký ức ngữ nghĩa và quy tắc ứng xử nhân vật."""

    def get_user_memory(self, user_id: str) -> dict | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT user_id, display_name, role_type, notes, pinned_notes FROM user_memories WHERE user_id = %s",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "user_id": row[0],
            "display_name": row[1],
            "role_type": row[2],
            "notes": row[3] or "",
            "pinned_notes": row[4] if len(row) > 4 and row[4] else "",
        }

    def upsert_user_memory(
        self,
        user_id: str,
        display_name: str,
        role_type: str = "member",
        notes: str = "",
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO user_memories (user_id, display_name, role_type, notes, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (user_id) DO UPDATE SET
                    display_name = EXCLUDED.display_name,
                    role_type = EXCLUDED.role_type,
                    notes = CASE WHEN EXCLUDED.notes <> '' THEN EXCLUDED.notes ELSE user_memories.notes END,
                    updated_at = now()
                """,
                (user_id, display_name, role_type, notes),
            )

    def set_user_notes(
        self,
        user_id: str,
        display_name: str,
        notes: str,
        role_type: str = "member",
        pinned: bool = False,
    ) -> None:
        col_name = "pinned_notes" if pinned else "notes"
        with self.pool.connection() as conn:
            conn.execute(
                f"""
                INSERT INTO user_memories (user_id, display_name, role_type, {col_name}, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (user_id) DO UPDATE SET
                    display_name = EXCLUDED.display_name,
                    role_type = EXCLUDED.role_type,
                    {col_name} = EXCLUDED.{col_name},
                    updated_at = now()
                """,
                (user_id, display_name, role_type, notes),
            )

    def update_auto_notes_if_unchanged(
        self,
        user_id: str,
        expected_notes: str,
        new_notes: str,
        display_name: str = "",
    ) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute(
                """
                UPDATE user_memories
                SET notes = %s,
                    display_name = COALESCE(NULLIF(%s, ''), display_name),
                    updated_at = now()
                WHERE user_id = %s AND COALESCE(notes, '') = %s
                """,
                (new_notes, display_name, user_id, expected_notes),
            )
            return cur.rowcount > 0

    def append_user_note(
        self,
        user_id: str,
        new_note: str,
        display_name: str = "",
        role_type: str = "member",
        pinned: bool = False,
    ) -> tuple[bool, str]:
        clean_note = new_note.strip()
        if not clean_note:
            return False, ""

        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT notes, display_name, role_type, pinned_notes FROM user_memories WHERE user_id = %s",
                (user_id,),
            ).fetchone()

            if row:
                curr_auto = row[0] or ""
                curr_name = row[1]
                curr_role = row[2]
                curr_pinned = row[3] if len(row) > 3 and row[3] else ""
                auto_items = [item.strip() for item in curr_auto.split('|') if item.strip()]
                pinned_items = [item.strip() for item in curr_pinned.split('|') if item.strip()]
                clean_lower = clean_note.lower()
                for item in pinned_items + auto_items:
                    item_lower = item.lower()
                    if clean_lower == item_lower or (len(clean_lower) >= 5 and clean_lower in item_lower):
                        return False, curr_pinned if pinned else curr_auto

                target_list = pinned_items if pinned else auto_items
                target_list.append(clean_note)
                final_notes = " | ".join(target_list)
                name_to_save = display_name if display_name else curr_name
                role_to_save = role_type if role_type != "member" else curr_role
                col_name = "pinned_notes" if pinned else "notes"
                conn.execute(
                    f"""
                    UPDATE user_memories
                    SET {col_name} = %s, display_name = %s, role_type = %s, updated_at = now()
                    WHERE user_id = %s
                    """,
                    (final_notes, name_to_save, role_to_save, user_id),
                )
                return True, final_notes

            col_name = "pinned_notes" if pinned else "notes"
            conn.execute(
                f"""
                INSERT INTO user_memories (user_id, display_name, role_type, {col_name}, updated_at)
                VALUES (%s, %s, %s, %s, now())
                """,
                (user_id, display_name or user_id, role_type, clean_note),
            )
            return True, clean_note

    def remove_user_note_at(self, user_id: str, index_1based: int) -> tuple[bool, str]:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT notes, pinned_notes FROM user_memories WHERE user_id = %s",
                (user_id,),
            ).fetchone()
            if not row:
                return False, ""
            auto_raw = row[0] or ""
            pinned_raw = row[1] if len(row) > 1 and row[1] else ""
            pinned_items = [item.strip() for item in pinned_raw.split('|') if item.strip()]
            auto_items = [item.strip() for item in auto_raw.split('|') if item.strip()]
            total_items = len(pinned_items) + len(auto_items)
            if total_items == 0 or index_1based < 1 or index_1based > total_items:
                return False, " | ".join(pinned_items + auto_items)

            if index_1based <= len(pinned_items):
                removed = pinned_items.pop(index_1based - 1)
                new_pinned = " | ".join(pinned_items)
                conn.execute(
                    "UPDATE user_memories SET pinned_notes = %s, updated_at = now() WHERE user_id = %s",
                    (new_pinned, user_id),
                )
                return True, removed

            auto_idx = index_1based - len(pinned_items) - 1
            removed = auto_items.pop(auto_idx)
            new_notes = " | ".join(auto_items)
            conn.execute(
                "UPDATE user_memories SET notes = %s, updated_at = now() WHERE user_id = %s",
                (new_notes, user_id),
            )
            return True, removed

    def reset_user_memory(self, user_id: str) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM user_memories WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM episodic_memories WHERE user_id = %s", (user_id,))

    def clear_all(self) -> tuple[int, int]:
        with self.pool.connection() as conn:
            msg_cur = conn.execute("DELETE FROM messages")
            mem_cur = conn.execute("DELETE FROM user_memories")
            conn.execute("DELETE FROM channel_summaries")
            conn.execute("DELETE FROM episodic_memories")
            return msg_cur.rowcount, mem_cur.rowcount

    def add_episodic_memory(
        self,
        session_id: str,
        user_id: str,
        content: str,
        embedding: list[float] | None,
        use_pgvector: bool = False,
        max_per_session: int = 200,
    ) -> None:
        clean = (content or "").strip()
        if not clean:
            return
        emb_json = json.dumps(embedding) if embedding else ""
        with self.pool.connection() as conn:
            if use_pgvector and embedding:
                vec_str = "[" + ",".join(f"{v:.6f}" for v in embedding) + "]"
                conn.execute(
                    """
                    INSERT INTO episodic_memories (session_id, user_id, content, embedding_json, embedding)
                    VALUES (%s, %s, %s, %s, %s::vector)
                    """,
                    (session_id, user_id, clean, emb_json, vec_str),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO episodic_memories (session_id, user_id, content, embedding_json)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (session_id, user_id, clean, emb_json),
                )
            conn.execute(
                """
                DELETE FROM episodic_memories
                WHERE session_id = %s
                  AND id NOT IN (
                      SELECT id FROM episodic_memories
                      WHERE session_id = %s
                      ORDER BY id DESC
                      LIMIT %s
                  )
                """,
                (session_id, session_id, max_per_session),
            )

    def search_episodic_memories(
        self,
        session_id: str,
        user_id: str,
        query_embedding: list[float],
        limit: int = 3,
        min_score: float = 0.55,
        use_pgvector: bool = False,
    ) -> list[str]:
        if not query_embedding:
            return []
        if use_pgvector:
            vec_str = "[" + ",".join(f"{v:.6f}" for v in query_embedding) + "]"
            try:
                with self.pool.connection() as conn:
                    rows = conn.execute(
                        """
                        SELECT content, 1 - (embedding <=> %s::vector) AS score
                        FROM episodic_memories
                        WHERE (session_id = %s OR (user_id <> '' AND user_id = %s))
                          AND embedding IS NOT NULL
                        ORDER BY embedding <=> %s::vector
                        LIMIT %s
                        """,
                        (vec_str, session_id, user_id, vec_str, limit),
                    ).fetchall()
                return [r[0] for r in rows if r[1] is not None and float(r[1]) >= min_score]
            except Exception:
                pass

        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT content, embedding_json
                FROM episodic_memories
                WHERE (session_id = %s OR (user_id <> '' AND user_id = %s))
                  AND embedding_json <> ''
                ORDER BY id DESC
                LIMIT 200
                """,
                (session_id, user_id),
            ).fetchall()

        scored: list[tuple[float, str]] = []
        seen: set[str] = set()
        for content, emb_json in rows:
            if content in seen:
                continue
            try:
                vec = json.loads(emb_json)
            except (TypeError, ValueError):
                continue
            score = _cosine_similarity(query_embedding, vec)
            if score >= min_score:
                seen.add(content)
                scored.append((score, content))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [content for _, content in scored[:limit]]

    @staticmethod
    def _persona_key(target: str = "", user_id: str | None = None) -> str | None:
        raw_uid = str(user_id).strip() if user_id is not None else ""
        if raw_uid:
            return f"id:{raw_uid}"
        cleaned = (target or "").strip().lower()
        if cleaned.startswith("id:") and cleaned[3:].isdigit():
            return cleaned
        if cleaned.isdigit() and len(cleaned) >= 15:
            return f"id:{cleaned}"
        return None

    def get_persona_rule(self, target_name: str = "", user_id: str | None = None) -> str | None:
        key = self._persona_key(target_name, user_id=user_id)
        if not key:
            return None
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT rule_text FROM persona_rules WHERE target_name = %s",
                (key,),
            ).fetchone()
        return row[0] if row else None

    def set_persona_rule(
        self,
        target_name: str,
        rule_text: str,
        user_id: str | None = None,
        display_label: str = "",
    ) -> None:
        key = self._persona_key(target_name, user_id=user_id)
        if not key:
            raise ValueError("Persona rule phải được gắn theo User ID.")
        label = (display_label or target_name or key[3:]).strip()
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO persona_rules (target_name, rule_text, display_label, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (target_name) DO UPDATE SET
                    rule_text = EXCLUDED.rule_text,
                    display_label = COALESCE(NULLIF(EXCLUDED.display_label, ''), persona_rules.display_label),
                    updated_at = now()
                """,
                (key, rule_text.strip(), label),
            )

    def delete_persona_rule(self, target_name: str = "", user_id: str | None = None) -> bool:
        key = self._persona_key(target_name, user_id=user_id) or (target_name or "").strip().lower()
        if not key:
            return False
        with self.pool.connection() as conn:
            cur = conn.execute("DELETE FROM persona_rules WHERE target_name = %s", (key,))
            return cur.rowcount > 0

    def list_persona_rules(self) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT target_name, rule_text, display_label FROM persona_rules ORDER BY target_name ASC"
            ).fetchall()
        return [
            {"target_name": r[0], "rule_text": r[1], "display_label": r[2] or ""}
            for r in rows
        ]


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
