"""Module quét bài viết Group Facebook siêu nhẹ bằng HTTP (curl_cffi) không cần mở Chromium."""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import re
import time
from datetime import datetime
from typing import Any

from src.fb_browser import ScrapedPost

logger = logging.getLogger("fb-lead-bot")

try:
    from curl_cffi import requests as cffi_requests
except ImportError:  # pragma: no cover
    cffi_requests = None  # type: ignore[assignment]


def load_fb_cookies_from_env() -> dict[str, str]:
    """Đọc cookie facebook.com từ biến môi trường FB_COOKIES_B64 hoặc FB_COOKIES_JSON."""
    raw_b64 = os.getenv("FB_COOKIES_B64", "").strip()
    raw_json = os.getenv("FB_COOKIES_JSON", "").strip()
    if not raw_b64 and not raw_json:
        return {}

    try:
        if raw_b64:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            cookies_list = json.loads(decoded)
        else:
            cookies_list = json.loads(raw_json)
        if not isinstance(cookies_list, list):
            return {}
        result: dict[str, str] = {}
        for item in cookies_list:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain") or ".facebook.com").lower()
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "")
            if name and "facebook.com" in domain:
                result[name] = value
        return result
    except Exception as exc:
        logger.warning("Không thể đọc FB_COOKIES từ biến môi trường cho HTTP scraper: %s", exc)
        return {}


def _format_relative_time(creation_ts: int, now_ts: float) -> str:
    """Chuyển Unix timestamp sang chuỗi thời gian tương đối tương thích với bộ chấm điểm."""
    diff_sec = max(0.0, now_ts - float(creation_ts))
    if diff_sec < 60:
        return "Vừa xong"
    if diff_sec < 3600:
        return f"{int(diff_sec // 60)} phút"
    if diff_sec < 86400:
        return f"{int(diff_sec // 3600)} giờ"
    days = int(diff_sec // 86400)
    if days <= 7:
        return f"{days} ngày"
    return datetime.fromtimestamp(creation_ts).strftime("%d/%m/%Y %H:%M")


def _extract_story_fields(story_obj: dict[str, Any]) -> tuple[str, str, str, str, int | None]:
    """Trích xuất (post_url, content, author_name, author_url, creation_time) từ 1 node Story JSON."""
    post_url = ""
    content = ""
    author_name = ""
    author_url = ""
    creation_time: int | None = None

    def _scan(node: Any, depth: int = 0) -> None:
        nonlocal post_url, content, author_name, author_url, creation_time
        if depth > 14:
            return
        if isinstance(node, dict):
            # Nội dung bài viết chính (ưu tiên chuỗi dài nhất >= 20 ký tự)
            msg = node.get("message")
            if isinstance(msg, dict):
                txt = msg.get("text")
                if isinstance(txt, str):
                    cleaned = txt.strip()
                    if len(cleaned) >= 20 and len(cleaned) > len(content):
                        content = cleaned

            # Thời gian đăng bài (Unix timestamp)
            ct = node.get("creation_time")
            if creation_time is None and isinstance(ct, int) and ct > 1_500_000_000:
                creation_time = ct

            # Đường dẫn bài viết
            if not post_url:
                for key in ("wwwURL", "permalink_url", "url"):
                    val = node.get(key)
                    if (
                        isinstance(val, str)
                        and ("/posts/" in val or "/permalink/" in val)
                        and "comment_id=" not in val
                    ):
                        post_url = val.split("?")[0]
                        break

            # Tác giả bài viết
            if not author_name:
                actors = node.get("actors")
                if isinstance(actors, list) and actors:
                    a0 = actors[0]
                    if isinstance(a0, dict) and a0.get("name"):
                        author_name = str(a0["name"]).strip()
                        raw_url = str(a0.get("url") or "").strip()
                        if raw_url:
                            author_url = (
                                raw_url.split("&")[0]
                                if "profile.php?id=" in raw_url
                                else raw_url.split("?")[0]
                            )
                        elif a0.get("id"):
                            author_url = f"https://www.facebook.com/profile.php?id={a0['id']}"

            for k, v in node.items():
                # Bỏ qua nhánh comment để không nhầm text/tác giả của bình luận
                if k in ("comments", "display_comments", "feedback", "ufi2_comment_list"):
                    continue
                _scan(v, depth + 1)
        elif isinstance(node, list):
            for item in node:
                _scan(item, depth + 1)

    _scan(story_obj)
    return post_url, content, author_name, author_url, creation_time


def extract_posts_from_group_html(
    html_text: str,
    max_posts: int = 10,
    max_age_days: int = 2,
) -> list[ScrapedPost]:
    """Phân tích HTML trang Group Facebook (Relay JSON) để lấy danh sách bài viết mới nhất."""
    scripts = re.findall(
        r'<script[^>]*type="application/json"[^>]*>(.*?)</script>',
        html_text,
        re.S,
    )
    now_ts = time.time()
    max_age_sec = float(max(0, max_age_days)) * 86400.0 if max_age_days >= 0 else None

    collected: dict[str, tuple[ScrapedPost, int | None]] = {}

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            cs = obj.get("comet_sections")
            if isinstance(cs, dict) and ("content" in cs or "context_layout" in cs):
                post_url, content, author_name, author_url, creation_time = _extract_story_fields(obj)
                if post_url and len(content) >= 20:
                    existing = collected.get(post_url)
                    # Giữ bản đầy đủ hơn (có author hoặc creation_time hoặc content dài hơn)
                    if existing is None or (
                        (existing[1] is None and creation_time is not None)
                        or (not existing[0].author_name and author_name)
                        or len(content) > len(existing[0].content)
                    ):
                        post_time = (
                            _format_relative_time(creation_time, now_ts)
                            if creation_time is not None
                            else ""
                        )
                        collected[post_url] = (
                            ScrapedPost(
                                post_url=post_url,
                                author_name=author_name,
                                author_profile_url=author_url,
                                content=content[:2000],
                                post_time=post_time,
                            ),
                            creation_time,
                        )
                return
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    for raw_script in scripts:
        if "comet_sections" not in raw_script:
            continue
        try:
            data = json.loads(raw_script)
        except Exception:
            continue
        _walk(data)

    # Lọc theo tuổi bài (nếu trích xuất được creation_time) và sắp xếp bài mới nhất lên trước
    items = list(collected.values())
    items.sort(key=lambda pair: pair[1] or 0, reverse=True)

    results: list[ScrapedPost] = []
    for post, creation_ts in items:
        if max_age_sec is not None and creation_ts is not None:
            if (now_ts - float(creation_ts)) > max_age_sec:
                continue
        results.append(post)
        if len(results) >= max_posts:
            break
    return results


class FacebookHttpScraper:
    """Quét bài viết Group Facebook bằng curl_cffi (giả lập TLS Chrome, ~40MB RAM, không cần Chromium)."""

    def __init__(
        self,
        cookies: dict[str, str] | None = None,
        proxy_server: str | None = None,
    ) -> None:
        self.cookies = cookies if cookies is not None else load_fb_cookies_from_env()
        self.proxy_server = proxy_server
        self._session = None

    @classmethod
    def is_available(cls) -> bool:
        return cffi_requests is not None

    def has_auth_cookies(self) -> bool:
        return "c_user" in self.cookies and "xs" in self.cookies

    def __enter__(self) -> "FacebookHttpScraper":
        if cffi_requests is None:
            raise RuntimeError("Chưa cài thư viện curl_cffi.")
        kwargs: dict[str, Any] = {"impersonate": "chrome"}
        if self.proxy_server:
            kwargs["proxies"] = {"http": self.proxy_server, "https": self.proxy_server}
        self._session = cffi_requests.Session(**kwargs)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def scrape_group_posts(
        self,
        group_url: str,
        max_posts: int = 10,
        max_age_days: int = 2,
    ) -> tuple[list[ScrapedPost], bool]:
        """Tải trang Group bằng HTTP và trích xuất bài viết.

        Trả về `(posts, ok)`: `ok=False` nếu bị chuyển hướng login/checkpoint hoặc lỗi mạng.
        """
        assert self._session is not None
        sep = "&" if "?" in group_url else "?"
        target_url = f"{group_url}{sep}sorting_setting=CHRONOLOGICAL"
        try:
            resp = self._session.get(
                target_url,
                cookies=self.cookies,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                    "Upgrade-Insecure-Requests": "1",
                },
                timeout=25,
            )
        except Exception as exc:
            logger.warning("HTTP scraper lỗi khi tải %s: %s", group_url, exc)
            return [], False

        final_url = str(getattr(resp, "url", "") or "").lower()
        if resp.status_code != 200 or "login" in final_url or "checkpoint" in final_url:
            logger.warning(
                "HTTP scraper bị chặn/chuyển hướng (%s -> %s).",
                resp.status_code,
                final_url,
            )
            return [], False

        posts = extract_posts_from_group_html(
            resp.text,
            max_posts=max_posts,
            max_age_days=max_age_days,
        )
        time.sleep(random.uniform(0.8, 1.8))
        return posts, True
