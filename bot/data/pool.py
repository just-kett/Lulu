from contextlib import contextmanager
import queue
import time
import psycopg


class DatabasePool:
    """Quản lý pool kết nối PostgreSQL nhẹ theo kiểu LifoQueue với tự động kiểm tra sức khỏe."""

    def __init__(self, dsn: str, max_size: int = 4, max_conn_age: int = 240):
        self.dsn = dsn
        self.max_conn_age = max_conn_age
        self._pool: queue.LifoQueue[tuple[psycopg.Connection, float]] = queue.LifoQueue(maxsize=max_size)

    @staticmethod
    def close_quietly(conn: psycopg.Connection) -> None:
        try:
            conn.close()
        except Exception:
            pass

    def _return_to_pool(self, conn: psycopg.Connection) -> None:
        if conn.closed or conn.broken:
            self.close_quietly(conn)
            return
        try:
            self._pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            self.close_quietly(conn)

    @contextmanager
    def connection(self):
        conn = None
        now = time.monotonic()
        while not self._pool.empty():
            try:
                candidate, last_used = self._pool.get_nowait()
            except queue.Empty:
                break
            if candidate.closed or candidate.broken or (now - last_used > self.max_conn_age):
                self.close_quietly(candidate)
                continue
            if now - last_used > 30:
                try:
                    with candidate.transaction():
                        candidate.execute("SELECT 1")
                except Exception:
                    self.close_quietly(candidate)
                    continue
            conn = candidate
            break

        if conn is None:
            conn = psycopg.connect(self.dsn, autocommit=True)

        try:
            with conn.transaction():
                yield conn
        except Exception:
            self.close_quietly(conn)
            raise
        else:
            self._return_to_pool(conn)

    def clear(self) -> None:
        while not self._pool.empty():
            try:
                conn, _ = self._pool.get_nowait()
                self.close_quietly(conn)
            except queue.Empty:
                break

    def health_check(self) -> bool:
        try:
            with self.connection() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:
            return False


class SchemaInitializer:
    """Khởi tạo và nâng cấp schema các bảng PostgreSQL cho LuLu."""

    def __init__(self, pool: DatabasePool):
        self.pool = pool
        self.pgvector_enabled: bool = False

    def ensure_schema(self) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id BIGSERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id, id)")
            conn.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS author_id TEXT;")
            conn.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS author_name TEXT;")
            conn.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS target_user_id TEXT;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_session_created ON messages(user_id, created_at DESC, id DESC)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memories (
                    user_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    role_type TEXT DEFAULT 'member',
                    notes TEXT DEFAULT '',
                    pinned_notes TEXT DEFAULT '',
                    updated_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute("ALTER TABLE user_memories ADD COLUMN IF NOT EXISTS pinned_notes TEXT DEFAULT '';")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS channel_summaries (
                    session_id TEXT PRIMARY KEY,
                    summary TEXT DEFAULT '',
                    updated_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS episodic_memories (
                    id BIGSERIAL PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    user_id TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    embedding_json TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_episodic_session_user ON episodic_memories(session_id, user_id, id DESC)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS banned_items (
                    id BIGSERIAL PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    item_type TEXT NOT NULL,
                    item_value TEXT NOT NULL,
                    display_label TEXT DEFAULT '',
                    created_by TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT now(),
                    UNIQUE (guild_id, item_type, item_value)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_banned_items_guild ON banned_items(guild_id, item_type)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_warnings (
                    id BIGSERIAL PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    issued_by TEXT DEFAULT 'auto',
                    active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_warnings_guild_user ON user_warnings(guild_id, user_id, active)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_mod_settings (
                    guild_id TEXT PRIMARY KEY,
                    max_warnings INT DEFAULT 3,
                    mute_minutes INT DEFAULT 10,
                    spam_limit INT DEFAULT 6,
                    spam_window INT DEFAULT 5,
                    block_invites BOOLEAN DEFAULT FALSE,
                    mod_log_channel_id TEXT DEFAULT '',
                    updated_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute("ALTER TABLE guild_mod_settings ADD COLUMN IF NOT EXISTS mute_minutes INT DEFAULT 10;")
            conn.execute("ALTER TABLE guild_mod_settings ADD COLUMN IF NOT EXISTS spam_limit INT DEFAULT 6;")
            conn.execute("ALTER TABLE guild_mod_settings ADD COLUMN IF NOT EXISTS spam_window INT DEFAULT 5;")
            conn.execute("ALTER TABLE guild_mod_settings ADD COLUMN IF NOT EXISTS block_invites BOOLEAN DEFAULT FALSE;")
            conn.execute("ALTER TABLE guild_mod_settings ADD COLUMN IF NOT EXISTS mod_log_channel_id TEXT DEFAULT '';")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS persona_rules (
                    target_name TEXT PRIMARY KEY,
                    rule_text TEXT NOT NULL,
                    display_label TEXT DEFAULT '',
                    updated_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
            conn.execute("ALTER TABLE persona_rules ADD COLUMN IF NOT EXISTS display_label TEXT DEFAULT '';")

            try:
                conn.execute("SAVEPOINT sp_pgvector;")
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector;")
                conn.execute("ALTER TABLE episodic_memories ADD COLUMN IF NOT EXISTS embedding vector(768);")
                conn.execute("RELEASE SAVEPOINT sp_pgvector;")
                self.pgvector_enabled = True
            except Exception:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT sp_pgvector;")
                except Exception:
                    pass
                self.pgvector_enabled = False
