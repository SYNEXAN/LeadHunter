"""Module tự động hóa trình duyệt Facebook bằng Playwright."""

import os
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus
from playwright.sync_api import BrowserContext, Page, sync_playwright, TimeoutError as PlaywrightTimeoutError


@dataclass
class ScrapedPost:
    """Thông tin một bài viết thu thập được từ Group Facebook."""

    post_url: str
    author_name: str
    author_profile_url: str
    content: str
    post_time: str = ""


def human_sleep(min_sec: float = 1.5, max_sec: float = 4.0) -> None:
    """Tạm dừng ngẫu nhiên để mô phỏng thao tác người thật."""
    time.sleep(random.uniform(min_sec, max_sec))


def human_type(page: Page, text: str) -> None:
    """Gõ văn bản từng ký tự với độ trễ ngẫu nhiên."""
    for ch in text:
        if ch == "\n":
            page.keyboard.press("Shift+Enter")
        else:
            page.keyboard.type(ch, delay=random.randint(35, 95))


class FacebookBrowser:
    """Quản lý phiên trình duyệt và các thao tác quét bài, comment, nhắn tin trên Facebook."""

    def __init__(
        self,
        profile_dir: Path,
        headless: bool = True,
        proxy_server: str | None = None,
        screenshot_path: Path | None = Path("./data/playwright_screen.jpg"),
    ) -> None:
        self.profile_dir = profile_dir
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        self.proxy_server = proxy_server
        self.screenshot_path = screenshot_path
        self._pw = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    def _snap(self) -> None:
        """Chụp khung hình hiện tại của Playwright (ghi atomic để Web UI đọc an toàn)."""
        if not self.screenshot_path or self.page is None:
            return
        try:
            self.screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.screenshot_path.with_suffix(".tmp.jpg")
            self.page.screenshot(path=str(tmp_path), type="jpeg", quality=68)
            os.replace(tmp_path, self.screenshot_path)
        except Exception:
            pass

    def __enter__(self) -> "FacebookBrowser":
        self._pw = sync_playwright().start()
        launch_kwargs: dict = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "viewport": {"width": 1366, "height": 860},
            "locale": "vi-VN",
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        }
        if self.proxy_server:
            launch_kwargs["proxy"] = {"server": self.proxy_server}

        self.context = self._pw.chromium.launch_persistent_context(**launch_kwargs)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(20000)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.context:
            self.context.close()
        if self._pw:
            self._pw.stop()

    def ensure_logged_in(self) -> bool:
        """Kiểm tra trạng thái đăng nhập Facebook."""
        assert self.page is not None
        self.page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
        human_sleep(2.5, 4.5)
        self._snap()

        if self.page.locator('input[name="email"]').count() > 0:
            return False
        return True

    def search_groups_by_keyword(self, keyword: str, max_groups: int = 5) -> list[str]:
        """Tìm kiếm danh sách URL Group Facebook theo từ khóa."""
        assert self.page is not None
        search_url = f"https://www.facebook.com/search/groups/?q={quote_plus(keyword)}"
        self.page.goto(search_url, wait_until="domcontentloaded")
        human_sleep(3.0, 5.0)
        self._snap()

        for _ in range(2):
            self.page.mouse.wheel(0, random.randint(500, 900))
            human_sleep(1.2, 2.5)
            self._snap()

        raw_links = self.page.evaluate(
            """() => {
                const anchors = Array.from(document.querySelectorAll('a[href*="/groups/"]'));
                return anchors.map(a => a.href.split('?')[0]);
            }"""
        )

        excluded = {"feed", "discover", "create", "joins", "notifications", "search"}
        found: list[str] = []
        seen: set[str] = set()
        for href in raw_links:
            m = re.match(r"^https?://(?:www\.)?facebook\.com/groups/([^/]+)/?$", href)
            if not m:
                continue
            slug = m.group(1).lower()
            if slug in excluded:
                continue
            clean_url = f"https://www.facebook.com/groups/{m.group(1)}"
            if clean_url not in seen:
                seen.add(clean_url)
                found.append(clean_url)
            if len(found) >= max_groups:
                break
        return found

    def scrape_group_posts(self, group_url: str, max_posts: int = 8) -> list[ScrapedPost]:
        """Mở Group (ưu tiên bài mới nhất) và trích xuất danh sách bài viết."""
        assert self.page is not None
        separator = "&" if "?" in group_url else "?"
        target_url = f"{group_url}{separator}sorting_setting=CHRONOLOGICAL"

        self.page.goto(target_url, wait_until="domcontentloaded")
        human_sleep(3.0, 5.0)
        self._snap()

        # Cuộn nhẹ để tải thêm bài viết
        for _ in range(3):
            self.page.mouse.wheel(0, random.randint(600, 1000))
            human_sleep(1.5, 3.0)
            self._snap()

        # Trích xuất thông tin bài viết chính từ các item trực tiếp của div[role="feed"]
        raw_posts = self.page.evaluate(
            """(limit) => {
                const feed = document.querySelector('div[role="feed"]');
                const feedItems = feed ? Array.from(feed.children) : [];

                const results = [];
                for (const item of feedItems) {
                    if (results.length >= limit) break;

                    const links = Array.from(item.querySelectorAll('a[href]'));
                    let postUrl = '';
                    let fallbackPostUrl = '';
                    let postTime = '';
                    let authorName = '';
                    let authorUrl = '';

                    // Tìm tác giả nằm ngoài phần comment (div[role="article"])
                    const authorCandidates = Array.from(
                        item.querySelectorAll('h2 a[href], h3 a[href], h4 a[href], strong a[href], span a[role="link"][href]')
                    ).filter(el => !el.closest('div[role="article"]'));

                    for (const authorEl of authorCandidates) {
                        const rawHref = authorEl.href || '';
                        const txt = authorEl.innerText.trim();
                        if (!txt || txt.length < 2) continue;
                        if (rawHref.includes('/user/') || rawHref.includes('profile.php') || (rawHref.includes('facebook.com/') && !rawHref.includes('/posts/'))) {
                            const userMatch = rawHref.match(/\\/user\\/(\\d+)/);
                            if (userMatch) {
                                authorUrl = `https://www.facebook.com/profile.php?id=${userMatch[1]}`;
                            } else {
                                authorUrl = rawHref.includes('profile.php?id=') ? rawHref.split('&')[0] : rawHref.split('?')[0];
                            }
                            authorName = txt;
                            break;
                        }
                    }

                    for (const a of links) {
                        const href = a.href || '';
                        if (href.includes('/posts/') || href.includes('/permalink/')) {
                            const clean = href.split('?')[0];
                            const linkText = (a.innerText || a.getAttribute('aria-label') || '').trim();
                            if (!href.includes('comment_id=') && !postUrl) {
                                postUrl = clean;
                                if (linkText && linkText.length <= 40) {
                                    postTime = linkText;
                                }
                            } else if (!fallbackPostUrl) {
                                fallbackPostUrl = clean;
                                if (!postTime && linkText && linkText.length <= 40) {
                                    postTime = linkText;
                                }
                            }
                        }
                    }
                    if (!postUrl) postUrl = fallbackPostUrl;
                    if (!postTime) {
                        const abbrEl = item.querySelector('abbr[title], span[id] a[aria-label]');
                        if (abbrEl) {
                            const t = (abbrEl.getAttribute('title') || abbrEl.getAttribute('aria-label') || abbrEl.innerText || '').trim();
                            if (t && t.length <= 50) postTime = t;
                        }
                    }

                    // Lấy nội dung bài viết chính (bỏ qua text của comment)
                    const msgEl =
                        item.querySelector('div[data-ad-preview="message"]') ||
                        item.querySelector('div[data-ad-comet-preview="message"]');
                    let content = msgEl ? msgEl.innerText.trim() : '';

                    if (!content) {
                        const textBlocks = Array.from(item.querySelectorAll('div[dir="auto"]'))
                            .filter(el => !el.closest('div[role="article"]') && !el.closest('ul') && !el.closest('form'))
                            .map(el => el.innerText.trim())
                            .filter(t => t.length >= 25 && t !== authorName);
                        if (textBlocks.length > 0) {
                            content = textBlocks.join('\\n');
                        }
                    }

                    if (postUrl && content.length >= 20) {
                        results.push({
                            post_url: postUrl,
                            author_name: authorName,
                            author_profile_url: authorUrl,
                            content: content.slice(0, 2000),
                            post_time: postTime
                        });
                    }
                }
                return results;
            }""",
            max_posts,
        )

        seen: set[str] = set()
        posts: list[ScrapedPost] = []
        for item in raw_posts:
            url = item["post_url"]
            if url in seen:
                continue
            seen.add(url)
            posts.append(
                ScrapedPost(
                    post_url=url,
                    author_name=item["author_name"],
                    author_profile_url=item["author_profile_url"],
                    content=item["content"],
                    post_time=item.get("post_time", ""),
                )
            )
        return posts

    def comment_on_post(self, post_url: str, comment_text: str) -> bool:
        """Mở bài viết và gửi bình luận."""
        assert self.page is not None
        try:
            self.page.goto(post_url, wait_until="domcontentloaded")
            human_sleep(2.5, 4.5)
            self._snap()

            comment_box = self.page.locator(
                'div[role="textbox"][aria-label*="bình luận" i], '
                'div[role="textbox"][aria-label*="comment" i]'
            ).first
            comment_box.wait_for(state="visible", timeout=10000)
            comment_box.click()
            human_sleep(0.8, 1.5)

            human_type(self.page, comment_text)
            self._snap()
            human_sleep(0.8, 1.8)
            self.page.keyboard.press("Enter")
            human_sleep(3.0, 5.0)
            self._snap()
            return True
        except PlaywrightTimeoutError:
            self._snap()
            return False

    def send_direct_message(self, author_profile_url: str, message_text: str) -> bool:
        """Vào trang cá nhân của người đăng, bấm Nhắn tin và gửi tin nhắn mở đầu."""
        assert self.page is not None
        if not author_profile_url:
            return False
        try:
            self.page.goto(author_profile_url, wait_until="domcontentloaded")
            human_sleep(2.5, 4.5)
            self._snap()

            msg_btn = self.page.locator(
                'div[role="button"][aria-label="Nhắn tin"], '
                'div[role="button"][aria-label="Message"], '
                'a[aria-label="Nhắn tin"], a[aria-label="Message"]'
            ).first
            msg_btn.wait_for(state="visible", timeout=10000)
            msg_btn.click()
            human_sleep(2.0, 3.5)
            self._snap()

            chat_box = self.page.locator(
                'div[role="textbox"][aria-label*="Tin nhắn" i], '
                'div[role="textbox"][aria-label*="Message" i]'
            ).last
            chat_box.wait_for(state="visible", timeout=10000)
            chat_box.click()
            human_sleep(0.6, 1.2)

            human_type(self.page, message_text)
            self._snap()
            human_sleep(0.8, 1.5)
            self.page.keyboard.press("Enter")
            human_sleep(2.5, 4.0)
            self._snap()
            return True
        except PlaywrightTimeoutError:
            self._snap()
            return False

    def check_and_reply_messenger(
        self, active_lead_names: set[str], reply_callback
    ) -> int:
        """
        Kiểm tra các đoạn chat có tin nhắn mới chưa đọc trên Messenger,
        chỉ xử lý các cuộc hội thoại thuộc danh sách lead đang chăm sóc.
        reply_callback(author_name, latest_user_msg) -> str | None
        """
        assert self.page is not None
        if not active_lead_names:
            return 0

        replied_count = 0
        try:
            self.page.goto("https://www.facebook.com/messages/t/", wait_until="domcontentloaded")
            human_sleep(3.0, 5.0)
            self._snap()

            # Tìm các thread có dấu hiệu chưa đọc hoặc nằm ở đầu danh sách
            threads = self.page.locator('div[role="grid"] div[role="row"]').all()[:10]
            for thread in threads:
                text = thread.inner_text().strip()
                matched_name = next(
                    (name for name in active_lead_names if name and name in text), None
                )
                if not matched_name:
                    continue

                # Kiểm tra nếu có dấu hiệu tin nhắn chưa đọc (aria-label hoặc bold)
                thread.click()
                human_sleep(2.0, 3.5)
                self._snap()

                # Lấy tin nhắn cuối cùng trong khung chat
                msgs = self.page.locator('div[role="main"] div[dir="auto"]').all()
                if not msgs:
                    continue
                latest_msg = msgs[-1].inner_text().strip()
                if not latest_msg:
                    continue

                reply_text = reply_callback(matched_name, latest_msg)
                if not reply_text:
                    continue

                chat_box = self.page.locator(
                    'div[role="textbox"][aria-label*="Tin nhắn" i], '
                    'div[role="textbox"][aria-label*="Message" i]'
                ).last
                chat_box.click()
                human_sleep(0.5, 1.2)
                human_type(self.page, reply_text)
                self._snap()
                human_sleep(0.8, 1.5)
                self.page.keyboard.press("Enter")
                human_sleep(2.0, 4.0)
                self._snap()
                replied_count += 1
        except Exception:
            pass

        return replied_count
