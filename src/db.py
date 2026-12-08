"""Quản lý cơ sở dữ liệu PostgreSQL để chống trùng lặp và lưu lịch sử tư vấn."""

import json
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import psycopg
from psycopg.rows import dict_row

try:
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover
    ConnectionPool = None  # type: ignore[assignment,misc]

_DB_LOCK = threading.RLock()
_DB_INSTANCES: dict[str, "LeadDatabase"] = {}
_INITIALIZED_URLS: set[str] = set()


def get_database(database_url: str) -> "LeadDatabase":
    """Trả về instance LeadDatabase dùng chung (singleton theo database_url)."""
    url = (database_url or "").strip()
    with _DB_LOCK:
        inst = _DB_INSTANCES.get(url)
        if inst is None:
            inst = LeadDatabase(url)
            _DB_INSTANCES[url] = inst
        return inst


class LeadDatabase:
    """Lưu trữ bài viết đã quét, bình luận, khách hàng đã tương tác và lịch sử hội thoại."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._pool = (
            ConnectionPool(
                conninfo=database_url,
                min_size=1,
                max_size=5,
                timeout=30,
                kwargs={"row_factory": dict_row},
            )
            if ConnectionPool is not None
            else None
        )
        with _DB_LOCK:
            if database_url not in _INITIALIZED_URLS:
                self._init_schema()
                _INITIALIZED_URLS.add(database_url)

    @contextmanager
    def _connect(self):
        if self._pool is not None:
            with self._pool.connection() as conn:
                with conn.transaction():
                    yield conn
        else:
            with psycopg.connect(self.database_url, row_factory=dict_row) as conn:
                yield conn

    def close(self) -> None:
        """Đóng connection pool khi tắt ứng dụng."""
        if self._pool is not None:
            self._pool.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    post_url TEXT PRIMARY KEY,
                    group_url TEXT NOT NULL,
                    author_name TEXT,
                    author_profile_url TEXT,
                    content TEXT NOT NULL,
                    is_lead INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    complexity_score INTEGER NOT NULL DEFAULT 3,
                    draft_comment_text TEXT,
                    commented INTEGER NOT NULL DEFAULT 0,
                    dm_sent INTEGER NOT NULL DEFAULT 0,
                    post_time TEXT,
                    comment_text TEXT,
                    comment_status TEXT,
                    commented_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS comments (
                    id SERIAL PRIMARY KEY,
                    post_url TEXT NOT NULL REFERENCES posts(post_url) ON DELETE CASCADE,
                    author_profile_url TEXT,
                    author_name TEXT,
                    comment_text TEXT NOT NULL,
                    comment_status TEXT,
                    commented_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id SERIAL PRIMARY KEY,
                    author_profile_url TEXT NOT NULL,
                    author_name TEXT,
                    post_url TEXT REFERENCES posts(post_url) ON DELETE SET NULL,
                    comment_id INTEGER REFERENCES comments(id) ON DELETE SET NULL,
                    role TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_stats (
                    stat_date TEXT PRIMARY KEY,
                    comments_count INTEGER NOT NULL DEFAULT 0,
                    dms_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS publish_tasks (
                    id SERIAL PRIMARY KEY,
                    target_type TEXT NOT NULL,
                    target_url TEXT NOT NULL,
                    content TEXT NOT NULL,
                    image_paths TEXT,
                    max_groups INTEGER NOT NULL DEFAULT 5,
                    status TEXT NOT NULL DEFAULT 'pending',
                    error_msg TEXT,
                    created_at TEXT NOT NULL,
                    published_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS publish_campaigns (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    post_to_profile INTEGER NOT NULL DEFAULT 1,
                    group_keywords TEXT NOT NULL DEFAULT '',
                    max_groups_per_keyword INTEGER NOT NULL DEFAULT 5,
                    topic TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL DEFAULT '',
                    auto_generate_image INTEGER NOT NULL DEFAULT 1,
                    default_content TEXT NOT NULL DEFAULT '',
                    default_image_paths TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active',
                    run_count INTEGER NOT NULL DEFAULT 0,
                    last_run_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT,
                    avatar_url TEXT,
                    password_hash TEXT,
                    google_sub TEXT,
                    provider TEXT NOT NULL DEFAULT 'local',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS keyword_groups_cache (
                    keyword TEXT PRIMARY KEY,
                    group_urls TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_logs (
                    id SERIAL PRIMARY KEY,
                    line TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

            conn.execute(
                "ALTER TABLE posts ADD COLUMN IF NOT EXISTS complexity_score INTEGER NOT NULL DEFAULT 3"
            )
            conn.execute(
                "ALTER TABLE posts ADD COLUMN IF NOT EXISTS draft_comment_text TEXT"
            )
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS post_url TEXT REFERENCES posts(post_url) ON DELETE SET NULL"
            )
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS comment_id INTEGER REFERENCES comments(id) ON DELETE SET NULL"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_comments_post_url ON comments(post_url)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_profile ON conversations(author_profile_url)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_post_url ON conversations(post_url)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_comment_id ON conversations(comment_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)"
            )

    def is_post_seen(self, post_url: str) -> bool:
        """Kiểm tra bài viết đã từng được quét chưa."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM posts WHERE post_url = %s", (post_url,)
            ).fetchone()
            return row is not None

    def get_seen_post_urls(self, post_urls: list[str]) -> set[str]:
        """Kiểm tra hàng loạt nhiều URL bài viết trong 1 query duy nhất."""
        unique_urls = list(dict.fromkeys(u for u in post_urls if u))
        if not unique_urls:
            return set()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT post_url FROM posts WHERE post_url = ANY(%s)",
                (unique_urls,),
            ).fetchall()
        return {str(r["post_url"]) for r in rows}

    def get_cached_keyword_groups(self, keyword: str, max_age_hours: float = 24.0) -> list[str] | None:
        """Lấy danh sách URL group đã cache theo từ khóa nếu chưa quá `max_age_hours` giờ."""
        norm_kw = (keyword or "").strip().lower()
        if not norm_kw:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT group_urls, updated_at FROM keyword_groups_cache WHERE keyword = %s",
                (norm_kw,),
            ).fetchone()
        if not row:
            return None
        try:
            updated_dt = datetime.fromisoformat(str(row["updated_at"]))
            if (datetime.utcnow() - updated_dt) > timedelta(hours=max_age_hours):
                return None
            urls = json.loads(row["group_urls"] or "[]")
            if isinstance(urls, list):
                return [str(u) for u in urls if u]
        except Exception:
            return None
        return None

    def set_cached_keyword_groups(self, keyword: str, group_urls: list[str]) -> None:
        """Lưu danh sách URL group tìm được theo từ khóa để tái sử dụng trong ngày."""
        norm_kw = (keyword or "").strip().lower()
        if not norm_kw:
            return
        now_iso = datetime.utcnow().isoformat()
        payload = json.dumps(list(dict.fromkeys(group_urls)), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO keyword_groups_cache (keyword, group_urls, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (keyword) DO UPDATE SET
                    group_urls = EXCLUDED.group_urls,
                    updated_at = EXCLUDED.updated_at
                """,
                (norm_kw, payload, now_iso),
            )

    def is_author_messaged(self, author_profile_url: str) -> bool:
        """Kiểm tra đã từng nhắn tin cho người này chưa để tránh spam."""
        if not author_profile_url:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM posts WHERE author_profile_url = %s AND dm_sent = 1",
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
        complexity_score: int = 3,
        draft_comment_text: str = "",
    ) -> None:
        """Lưu thông tin bài viết sau khi AI phân loại."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO posts (
                    post_url, group_url, author_name, author_profile_url,
                    content, is_lead, reason, complexity_score, draft_comment_text,
                    post_time, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (post_url) DO NOTHING
                """,
                (
                    post_url,
                    group_url,
                    author_name,
                    author_profile_url,
                    content,
                    1 if is_lead else 0,
                    reason,
                    int(complexity_score),
                    draft_comment_text,
                    post_time,
                    datetime.utcnow().isoformat(),
                ),
            )

    def get_pending_lead_candidates(self, max_age_hours: float = 2.0) -> list[dict]:
        """Lấy các bài LEAD chưa được comment trong khoảng `max_age_hours` giờ gần nhất để chấm điểm chọn bài."""
        cutoff = (datetime.utcnow() - timedelta(hours=max_age_hours)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT post_url, group_url, author_name, author_profile_url,
                       content, reason, complexity_score, draft_comment_text,
                       post_time, created_at
                FROM posts
                WHERE is_lead = 1
                  AND commented = 0
                  AND COALESCE(draft_comment_text, '') <> ''
                  AND created_at >= %s
                ORDER BY created_at DESC
                """,
                (cutoff,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_commented(
        self,
        post_url: str,
        comment_text: str = "",
        comment_status: str = "Đã gửi",
    ) -> int | None:
        """Đánh dấu đã bình luận, lưu vào bảng `comments`, liên kết hội thoại và tăng bộ đếm ngày."""
        today = date.today().isoformat()
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_utc = datetime.utcnow().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET commented = 1, comment_text = %s, comment_status = %s, commented_at = %s
                WHERE post_url = %s
                """,
                (comment_text, comment_status, now_local, post_url),
            )
            post_row = conn.execute(
                "SELECT author_profile_url, author_name FROM posts WHERE post_url = %s",
                (post_url,),
            ).fetchone()
            comment_row = conn.execute(
                """
                INSERT INTO comments (
                    post_url, author_profile_url, author_name,
                    comment_text, comment_status, commented_at, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    post_url,
                    post_row["author_profile_url"] if post_row else "",
                    post_row["author_name"] if post_row else "",
                    comment_text or "",
                    comment_status,
                    now_local,
                    now_utc,
                ),
            ).fetchone()
            comment_id = int(comment_row["id"]) if comment_row else None
            if comment_id is not None:
                conn.execute(
                    """
                    UPDATE conversations
                    SET comment_id = %s
                    WHERE post_url = %s AND comment_id IS NULL
                    """,
                    (comment_id, post_url),
                )
            conn.execute(
                """
                INSERT INTO daily_stats (stat_date, comments_count, dms_count)
                VALUES (%s, 1, 0)
                ON CONFLICT (stat_date) DO UPDATE SET comments_count = daily_stats.comments_count + 1
                """,
                (today,),
            )
            return comment_id

    def mark_dm_sent(self, post_url: str) -> None:
        """Đánh dấu đã gửi tin nhắn mở đầu và tăng bộ đếm trong ngày."""
        today = date.today().isoformat()
        with self._connect() as conn:
            conn.execute("UPDATE posts SET dm_sent = 1 WHERE post_url = %s", (post_url,))
            conn.execute(
                """
                INSERT INTO daily_stats (stat_date, comments_count, dms_count)
                VALUES (%s, 0, 1)
                ON CONFLICT (stat_date) DO UPDATE SET dms_count = daily_stats.dms_count + 1
                """,
                (today,),
            )

    def get_today_counts(self) -> tuple[int, int]:
        """Trả về (số comment hôm nay, số DM hôm nay)."""
        today = date.today().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT comments_count, dms_count FROM daily_stats WHERE stat_date = %s",
                (today,),
            ).fetchone()
            if not row:
                return (0, 0)
            return (int(row["comments_count"]), int(row["dms_count"]))

    def get_recent_comments_count(self, hours: float = 2.0) -> int:
        """Đếm số bài đã comment thành công trong `hours` giờ gần nhất."""
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM posts
                WHERE commented = 1 AND commented_at IS NOT NULL AND commented_at >= %s
                """,
                (cutoff,),
            ).fetchone()
            return int(row["total"]) if row else 0

    def get_last_commented_at(self) -> datetime | None:
        """Lấy thời điểm comment thành công gần nhất (theo giờ local)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT commented_at
                FROM posts
                WHERE commented = 1 AND commented_at IS NOT NULL
                ORDER BY commented_at DESC
                LIMIT 1
                """
            ).fetchone()
            if not row or not row["commented_at"]:
                return None
            try:
                return datetime.strptime(str(row["commented_at"]), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None

    def append_message(
        self,
        author_profile_url: str,
        author_name: str,
        role: str,
        message: str,
        post_url: str | None = None,
        comment_id: int | None = None,
    ) -> None:
        """Lưu lịch sử tin nhắn với khách hàng và tự động liên kết bài viết + comment."""
        with self._connect() as conn:
            resolved_post_url = post_url
            if not resolved_post_url and author_profile_url:
                post_row = conn.execute(
                    """
                    SELECT post_url
                    FROM posts
                    WHERE author_profile_url = %s
                    ORDER BY dm_sent DESC, commented DESC, created_at DESC
                    LIMIT 1
                    """,
                    (author_profile_url,),
                ).fetchone()
                if post_row:
                    resolved_post_url = post_row["post_url"]

            resolved_comment_id = comment_id
            if resolved_comment_id is None and resolved_post_url:
                c_row = conn.execute(
                    "SELECT id FROM comments WHERE post_url = %s ORDER BY id DESC LIMIT 1",
                    (resolved_post_url,),
                ).fetchone()
                if c_row:
                    resolved_comment_id = int(c_row["id"])

            conn.execute(
                """
                INSERT INTO conversations (
                    author_profile_url, author_name, post_url, comment_id, role, message, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    author_profile_url,
                    author_name,
                    resolved_post_url,
                    resolved_comment_id,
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
                WHERE author_profile_url = %s
                ORDER BY id DESC LIMIT %s
                """,
                (author_profile_url, limit),
            ).fetchall()
        return [{"role": r["role"], "message": r["message"]} for r in reversed(rows)]

    def get_conversation_with_context(
        self, author_profile_url: str, limit: int = 20
    ) -> list[dict]:
        """Lấy lịch sử hội thoại kèm nội dung bài viết và nội dung comment đã liên kết."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.author_profile_url, c.author_name, c.role, c.message, c.created_at,
                       c.post_url, p.content AS post_content,
                       c.comment_id, cm.comment_text AS comment_content
                FROM conversations c
                LEFT JOIN posts p ON p.post_url = c.post_url
                LEFT JOIN comments cm ON cm.id = c.comment_id
                WHERE c.author_profile_url = %s
                ORDER BY c.id DESC
                LIMIT %s
                """,
                (author_profile_url, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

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
                "SELECT author_profile_url FROM posts WHERE author_name = %s AND dm_sent = 1 LIMIT 1",
                (author_name,),
            ).fetchone()
        return row["author_profile_url"] if row else None

    def get_last_recorded_message(self, author_profile_url: str) -> str | None:
        """Lấy nội dung tin nhắn gần nhất đã lưu trong DB cho khách hàng này."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT message FROM conversations WHERE author_profile_url = %s ORDER BY id DESC LIMIT 1",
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

    def get_leads_summary(self, max_comments: int, max_dms: int) -> dict:
        """Tổng hợp thống kê hôm nay và 25 bài viết/lead gần nhất cho Web UI."""
        summary = {
            "today_comments": 0,
            "today_dms": 0,
            "max_comments_per_day": max_comments,
            "max_dms_per_day": max_dms,
            "total_posts": 0,
            "total_leads": 0,
            "recent_leads": [],
        }
        today = date.today().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT comments_count, dms_count FROM daily_stats WHERE stat_date = %s",
                (today,),
            ).fetchone()
            if row:
                summary["today_comments"] = int(row["comments_count"])
                summary["today_dms"] = int(row["dms_count"])

            counts = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(is_lead), 0) AS leads FROM posts"
            ).fetchone()
            if counts:
                summary["total_posts"] = int(counts["total"])
                summary["total_leads"] = int(counts["leads"])

            rows = conn.execute(
                """
                SELECT post_url, author_name, content, is_lead, reason, commented, dm_sent,
                       post_time, comment_text, comment_status, commented_at, created_at
                FROM posts
                ORDER BY is_lead DESC, created_at DESC
                LIMIT 25
                """
            ).fetchall()
            summary["recent_leads"] = [dict(r) for r in rows]
        return summary

    def enqueue_publish_task(
        self,
        target_type: str,
        target_url: str,
        content: str,
        image_paths: list[str] | None = None,
        max_groups: int = 5,
    ) -> int:
        """Thêm một tác vụ đăng bài vào hàng đợi."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        images_json = json.dumps(image_paths or [], ensure_ascii=False)
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO publish_tasks (target_type, target_url, content, image_paths, max_groups, status, created_at)
                VALUES (%s, %s, %s, %s, %s, 'pending', %s)
                RETURNING id
                """,
                (target_type, target_url, content, images_json, max(1, int(max_groups)), now_str),
            ).fetchone()
            return int(row["id"]) if row else 0

    def get_pending_publish_tasks(self, limit: int = 20) -> list[dict]:
        """Lấy danh sách tác vụ đăng bài đang chờ xử lý."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, target_type, target_url, content, image_paths, max_groups, status, error_msg, created_at, published_at
                FROM publish_tasks
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_publish_tasks(self, limit: int = 50) -> list[dict]:
        """Lấy danh sách tác vụ đăng bài gần nhất để hiển thị trên UI."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, target_type, target_url, content, image_paths, max_groups, status, error_msg, created_at, published_at
                FROM publish_tasks
                ORDER BY id DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_publish_task_done(self, task_id: int, note: str | None = None) -> None:
        """Đánh dấu đã đăng bài thành công."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                "UPDATE publish_tasks SET status = 'done', error_msg = %s, published_at = %s WHERE id = %s",
                (note, now_str, task_id),
            )

    def mark_publish_task_failed(self, task_id: int, error_msg: str) -> None:
        """Đánh dấu đăng bài thất bại kèm thông báo lỗi."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE publish_tasks SET status = 'failed', error_msg = %s WHERE id = %s",
                (error_msg, task_id),
            )

    def delete_publish_task(self, task_id: int) -> None:
        """Xóa một tác vụ đăng bài khỏi hàng đợi/lịch sử."""
        with self._connect() as conn:
            conn.execute("DELETE FROM publish_tasks WHERE id = %s", (task_id,))

    def create_publish_campaign(
        self,
        name: str,
        post_to_profile: bool,
        group_keywords: list[str],
        max_groups_per_keyword: int,
        topic: str,
        purpose: str,
        auto_generate_image: bool,
        default_content: str = "",
        default_image_paths: list[str] | None = None,
    ) -> int:
        """Tạo mới một chiến dịch đăng bài để lưu và tái sử dụng."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        kw_str = "\n".join(k.strip() for k in group_keywords if k.strip())
        imgs_json = json.dumps(default_image_paths or [], ensure_ascii=False)
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO publish_campaigns (
                    name, post_to_profile, group_keywords, max_groups_per_keyword,
                    topic, purpose, auto_generate_image, default_content, default_image_paths,
                    status, run_count, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', 0, %s, %s)
                RETURNING id
                """,
                (
                    name.strip(),
                    1 if post_to_profile else 0,
                    kw_str,
                    max(1, min(25, int(max_groups_per_keyword or 5))),
                    topic.strip(),
                    purpose.strip(),
                    1 if auto_generate_image else 0,
                    default_content.strip(),
                    imgs_json,
                    now_str,
                    now_str,
                ),
            ).fetchone()
            return int(row["id"]) if row else 0

    def update_publish_campaign(
        self,
        campaign_id: int,
        name: str,
        post_to_profile: bool,
        group_keywords: list[str],
        max_groups_per_keyword: int,
        topic: str,
        purpose: str,
        auto_generate_image: bool,
        default_content: str = "",
        default_image_paths: list[str] | None = None,
    ) -> None:
        """Cập nhật thông tin một chiến dịch đăng bài đã lưu."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        kw_str = "\n".join(k.strip() for k in group_keywords if k.strip())
        imgs_json = json.dumps(default_image_paths or [], ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE publish_campaigns
                SET name = %s, post_to_profile = %s, group_keywords = %s, max_groups_per_keyword = %s,
                    topic = %s, purpose = %s, auto_generate_image = %s, default_content = %s,
                    default_image_paths = %s, updated_at = %s
                WHERE id = %s
                """,
                (
                    name.strip(),
                    1 if post_to_profile else 0,
                    kw_str,
                    max(1, min(25, int(max_groups_per_keyword or 5))),
                    topic.strip(),
                    purpose.strip(),
                    1 if auto_generate_image else 0,
                    default_content.strip(),
                    imgs_json,
                    now_str,
                    campaign_id,
                ),
            )

    def get_publish_campaigns(self, limit: int = 50) -> list[dict]:
        """Lấy danh sách chiến dịch đăng bài đã lưu."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, post_to_profile, group_keywords, max_groups_per_keyword,
                       topic, purpose, auto_generate_image, default_content, default_image_paths,
                       status, run_count, last_run_at, created_at, updated_at
                FROM publish_campaigns
                ORDER BY id DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_publish_campaign(self, campaign_id: int) -> dict | None:
        """Lấy chi tiết một chiến dịch đăng bài theo ID."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, post_to_profile, group_keywords, max_groups_per_keyword,
                       topic, purpose, auto_generate_image, default_content, default_image_paths,
                       status, run_count, last_run_at, created_at, updated_at
                FROM publish_campaigns
                WHERE id = %s
                """,
                (campaign_id,),
            ).fetchone()
        return dict(row) if row else None

    def record_campaign_run(self, campaign_id: int) -> None:
        """Ghi nhận thêm 1 lượt chạy cho chiến dịch."""
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE publish_campaigns
                SET run_count = run_count + 1, last_run_at = %s, updated_at = %s
                WHERE id = %s
                """,
                (now_str, now_str, campaign_id),
            )

    def delete_publish_campaign(self, campaign_id: int) -> None:
        """Xóa một chiến dịch đăng bài."""
        with self._connect() as conn:
            conn.execute("DELETE FROM publish_campaigns WHERE id = %s", (campaign_id,))

    def get_known_group_urls(self, limit: int = 50) -> list[str]:
        """Lấy danh sách URL các group đã từng quét trong DB."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_url FROM posts WHERE group_url IS NOT NULL AND group_url != '' LIMIT %s",
                (limit,),
            ).fetchall()
        return [str(r["group_url"]) for r in rows]

    # ---------- Quản lý tài khoản & phiên đăng nhập Web UI ----------

    def get_user_by_email(self, email: str) -> dict | None:
        normalized = email.strip().lower()
        if not normalized:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, email, name, avatar_url, password_hash, google_sub, provider, created_at FROM users WHERE email = %s",
                (normalized,),
            ).fetchone()
        return dict(row) if row else None

    def create_local_user(self, email: str, name: str, password_hash: str) -> dict:
        normalized = email.strip().lower()
        now_iso = datetime.utcnow().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO users (email, name, password_hash, provider, created_at, updated_at)
                VALUES (%s, %s, %s, 'local', %s, %s)
                RETURNING id, email, name, avatar_url, provider, created_at
                """,
                (normalized, name.strip() or normalized.split("@")[0], password_hash, now_iso, now_iso),
            ).fetchone()
        return dict(row)

    def upsert_google_user(self, email: str, name: str, avatar_url: str, google_sub: str) -> dict:
        normalized = email.strip().lower()
        now_iso = datetime.utcnow().isoformat()
        display_name = name.strip() or normalized.split("@")[0]
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO users (email, name, avatar_url, google_sub, provider, created_at, updated_at)
                VALUES (%s, %s, %s, %s, 'google', %s, %s)
                ON CONFLICT (email) DO UPDATE SET
                    name = COALESCE(NULLIF(EXCLUDED.name, ''), users.name),
                    avatar_url = COALESCE(NULLIF(EXCLUDED.avatar_url, ''), users.avatar_url),
                    google_sub = COALESCE(NULLIF(EXCLUDED.google_sub, ''), users.google_sub),
                    provider = CASE WHEN users.password_hash IS NOT NULL THEN 'both' ELSE 'google' END,
                    updated_at = EXCLUDED.updated_at
                RETURNING id, email, name, avatar_url, provider, created_at
                """,
                (normalized, display_name, avatar_url or "", google_sub or "", now_iso, now_iso),
            ).fetchone()
        return dict(row)

    def create_session(self, user_id: int, token: str, ttl_days: int = 7) -> None:
        now = datetime.utcnow()
        expires_at = (now + timedelta(days=ttl_days)).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (%s, %s, %s, %s)",
                (token, user_id, expires_at, now.isoformat()),
            )
            # Dọn các session đã hết hạn
            conn.execute("DELETE FROM sessions WHERE expires_at < %s", (now.isoformat(),))

    def get_session_user(self, token: str) -> dict | None:
        if not token:
            return None
        now_iso = datetime.utcnow().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.email, u.name, u.avatar_url, u.provider
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = %s AND s.expires_at >= %s
                """,
                (token, now_iso),
            ).fetchone()
        return dict(row) if row else None

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = %s", (token,))

    # ---------- Lưu trữ log tiến trình bền vững (chống mất log khi Render restart/OOM) ----------

    def append_bot_logs(self, lines: list[str], max_rows: int = 1500) -> None:
        """Ghi hàng loạt dòng log tiến trình vào PostgreSQL và giữ tối đa `max_rows` dòng gần nhất."""
        cleaned = [str(ln).rstrip("\r\n") for ln in lines if str(ln).strip()]
        if not cleaned:
            return
        now_iso = datetime.utcnow().isoformat()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO bot_logs (line, created_at) VALUES (%s, %s)",
                    [(ln, now_iso) for ln in cleaned],
                )
            conn.execute(
                """
                DELETE FROM bot_logs
                WHERE id <= (SELECT COALESCE(MAX(id), 0) - %s FROM bot_logs)
                """,
                (max(200, int(max_rows)),),
            )

    def get_recent_bot_logs(self, limit: int = 300) -> list[str]:
        """Lấy `limit` dòng log gần nhất từ PostgreSQL theo đúng thứ tự thời gian."""
        lim = min(max(int(limit), 10), 2000)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT line
                FROM (
                    SELECT id, line FROM bot_logs ORDER BY id DESC LIMIT %s
                ) sub
                ORDER BY id ASC
                """,
                (lim,),
            ).fetchall()
        return [str(r["line"]) for r in rows]

    def clear_bot_logs(self) -> None:
        """Xóa toàn bộ log tiến trình đã lưu trong PostgreSQL."""
        with self._connect() as conn:
            conn.execute("DELETE FROM bot_logs")
