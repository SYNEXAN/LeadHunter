"""Quản lý cơ sở dữ liệu SQLite để chống trùng lặp và lưu lịch sử tư vấn."""

import sqlite3
from datetime import date, datetime
from pathlib import Path


class LeadDatabase:
    """Lưu trữ bài viết đã quét, khách hàng đã tương tác và lịch sử hội thoại."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    post_url TEXT PRIMARY KEY,
                    group_url TEXT NOT NULL,
                    author_name TEXT,
                    author_profile_url TEXT,
                    content TEXT NOT NULL,
                    is_lead INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    commented INTEGER NOT NULL DEFAULT 0,
                    dm_sent INTEGER NOT NULL DEFAULT 0,
                    post_time TEXT,
                    comment_text TEXT,
                    comment_status TEXT,
                    commented_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    author_profile_url TEXT NOT NULL,
                    author_name TEXT,
                    role TEXT NOT NULL, -- 'user' hoặc 'assistant'
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_stats (
                    stat_date TEXT PRIMARY KEY,
                    comments_count INTEGER NOT NULL DEFAULT 0,
                    dms_count INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(posts)").fetchall()
            }
            for col in ("post_time", "comment_text", "comment_status", "commented_at"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE posts ADD COLUMN {col} TEXT")

    def is_post_seen(self, post_url: str) -> bool:
        """Kiểm tra bài viết đã từng được quét chưa."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM posts WHERE post_url = ?", (post_url,)
            ).fetchone()
            return row is not None

    def is_author_messaged(self, author_profile_url: str) -> bool:
        """Kiểm tra đã từng nhắn tin cho người này chưa để tránh spam."""
        if not author_profile_url:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM posts WHERE author_profile_url = ? AND dm_sent = 1",
                (author_profile_url,),
            ).fetchone()
            return row is not None

    def save_post(
        self,
        post_url: str,
        group_url: str,
        author_name: str,
        author_profile_url: str,
        content: str,
        is_lead: bool,
        reason: str,
        post_time: str = "",
    ) -> None:
        """Lưu thông tin bài viết sau khi AI phân loại."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO posts (
                    post_url, group_url, author_name, author_profile_url,
                    content, is_lead, reason, post_time, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_url,
                    group_url,
                    author_name,
                    author_profile_url,
                    content,
                    1 if is_lead else 0,
                    reason,
                    post_time,
                    datetime.utcnow().isoformat(),
                ),
            )

    def mark_commented(
        self,
        post_url: str,
        comment_text: str = "",
        comment_status: str = "Đã gửi",
    ) -> None:
        """Đánh dấu đã bình luận, lưu nội dung comment, thời gian comment và tăng bộ đếm trong ngày."""
        today = date.today().isoformat()
        commented_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET commented = 1, comment_text = ?, comment_status = ?, commented_at = ?
                WHERE post_url = ?
                """,
                (comment_text, comment_status, commented_at, post_url),
            )
            conn.execute(
                """
                INSERT INTO daily_stats (stat_date, comments_count, dms_count)
                VALUES (?, 1, 0)
                ON CONFLICT(stat_date) DO UPDATE SET comments_count = comments_count + 1
                """,
                (today,),
            )

    def mark_dm_sent(self, post_url: str) -> None:
        """Đánh dấu đã gửi tin nhắn mở đầu và tăng bộ đếm trong ngày."""
        today = date.today().isoformat()
        with self._connect() as conn:
            conn.execute("UPDATE posts SET dm_sent = 1 WHERE post_url = ?", (post_url,))
            conn.execute(
                """
                INSERT INTO daily_stats (stat_date, comments_count, dms_count)
                VALUES (?, 0, 1)
                ON CONFLICT(stat_date) DO UPDATE SET dms_count = dms_count + 1
                """,
                (today,),
            )

    def get_today_counts(self) -> tuple[int, int]:
        """Trả về (số comment hôm nay, số DM hôm nay)."""
        today = date.today().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT comments_count, dms_count FROM daily_stats WHERE stat_date = ?",
                (today,),
            ).fetchone()
            if not row:
                return (0, 0)
            return (int(row["comments_count"]), int(row["dms_count"]))

    def append_message(
        self, author_profile_url: str, author_name: str, role: str, message: str
    ) -> None:
        """Lưu lịch sử tin nhắn với một khách hàng."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations (author_profile_url, author_name, role, message, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    author_profile_url,
                    author_name,
                    role,
                    message,
                    datetime.utcnow().isoformat(),
                ),
            )

    def get_conversation_history(
        self, author_profile_url: str, limit: int = 12
    ) -> list[dict[str, str]]:
        """Lấy lịch sử hội thoại gần nhất của một khách hàng."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, message FROM conversations
                WHERE author_profile_url = ?
                ORDER BY id DESC LIMIT ?
                """,
                (author_profile_url, limit),
            ).fetchall()
        return [{"role": r["role"], "message": r["message"]} for r in reversed(rows)]

    def get_active_lead_names(self) -> set[str]:
        """Lấy danh sách tên các khách hàng đã từng được bot nhắn tin."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT author_name FROM posts WHERE dm_sent = 1 AND author_name != ''"
            ).fetchall()
        return {r["author_name"] for r in rows}

    def get_profile_by_name(self, author_name: str) -> str | None:
        """Tìm URL profile từ tên tác giả đã lưu."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT author_profile_url FROM posts WHERE author_name = ? AND dm_sent = 1 LIMIT 1",
                (author_name,),
            ).fetchone()
        return row["author_profile_url"] if row else None

    def get_last_recorded_message(self, author_profile_url: str) -> str | None:
        """Lấy nội dung tin nhắn gần nhất đã lưu trong DB cho khách hàng này."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT message FROM conversations WHERE author_profile_url = ? ORDER BY id DESC LIMIT 1",
                (author_profile_url,),
            ).fetchone()
        return row["message"] if row else None

    def get_commented_posts(self) -> list[dict[str, str]]:
        """Lấy danh sách các bài viết đã comment, mới nhất trước."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT post_url, group_url, author_name, author_profile_url,
                       content, reason, post_time, comment_text, comment_status, commented_at, created_at
                FROM posts
                WHERE commented = 1
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]
