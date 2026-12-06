import json

from data.repositories.base import BaseRepository, _cosine_similarity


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
