"""Module tự động hóa trình duyệt Facebook bằng Playwright."""

import base64
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus
from playwright.sync_api import BrowserContext, Locator, Page, sync_playwright, TimeoutError as PlaywrightTimeoutError

logger = logging.getLogger("fb-lead-bot")


_GROUP_EXCLUDED_SLUGS = {"feed", "discover", "create", "joins", "notifications", "search"}
_ENGLISH_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def estimate_post_age_minutes(post_time: str, now: datetime | None = None) -> float:
    """Ước lượng độ tuổi bài viết theo phút (càng nhỏ càng mới đăng) để ưu tiên comment bài mới nhất."""
    raw = (post_time or "").strip().lower()
    if not raw:
        return float("inf")

    ref = now or datetime.now()
    normalized = re.sub(r"\s+", " ", raw)

    if any(tok in normalized for tok in ("vừa xong", "just now", "vài giây", "few seconds")):
        return 0.5

    sec_match = re.search(r"(\d+)\s*(?:giây|secs?|seconds?)\b|^(\d+)\s*s$", normalized)
    if sec_match:
        val = int(sec_match.group(1) or sec_match.group(2))
        return max(0.1, val / 60.0)

    min_match = re.search(r"(\d+)\s*(?:phút|mins?|minutes?)\b|^(\d+)\s*m$", normalized)
    if min_match:
        val = int(min_match.group(1) or min_match.group(2))
        return float(val)

    hr_match = re.search(r"(\d+)\s*(?:giờ|hrs?|hours?)\b|^(\d+)\s*h$", normalized)
    if hr_match:
        val = int(hr_match.group(1) or hr_match.group(2))
        return float(val * 60)

    time_match = re.search(r"\b(\d{1,2}):(\d{2})\b", normalized)

    if "hôm nay" in normalized or "today" in normalized:
        if time_match:
            hh, mm = int(time_match.group(1)), int(time_match.group(2))
            try:
                dt = ref.replace(hour=hh, minute=mm, second=0, microsecond=0)
                return max(0.0, (ref - dt).total_seconds() / 60.0)
            except ValueError:
                pass
        return 360.0

    if "hôm qua" in normalized or "yesterday" in normalized:
        if time_match:
            hh, mm = int(time_match.group(1)), int(time_match.group(2))
            try:
                dt = (ref - timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
                return max(0.0, (ref - dt).total_seconds() / 60.0)
            except ValueError:
                pass
        return 1440.0

    day_match = re.search(r"(\d+)\s*(?:ngày|days?)\b|^(\d+)\s*d$", normalized)
    if day_match:
        val = int(day_match.group(1) or day_match.group(2))
        return float(val * 1440)

    def _calendar_age_minutes(year: int, month: int, day: int, has_year: bool) -> float:
        try:
            post_date = datetime(year, month, day).date()
        except ValueError:
            return float("inf")
        ref_date = ref.date()
        if not has_year and post_date > ref_date:
            try:
                post_date = datetime(year - 1, month, day).date()
            except ValueError:
                return float("inf")
        hh, mm = (int(time_match.group(1)), int(time_match.group(2))) if time_match else (12, 0)
        try:
            post_dt = datetime(post_date.year, post_date.month, post_date.day, hh, mm)
        except ValueError:
            post_dt = datetime(post_date.year, post_date.month, post_date.day, 12, 0)
        return max(0.0, (ref - post_dt).total_seconds() / 60.0)

    vi_date_match = re.search(r"(\d{1,2})\s*(?:tháng|thg)\s*(\d{1,2})(?:[,\s]+(\d{4}))?", normalized)
    if vi_date_match:
        day = int(vi_date_match.group(1))
        month = int(vi_date_match.group(2))
        year = int(vi_date_match.group(3)) if vi_date_match.group(3) else ref.year
        return _calendar_age_minutes(year, month, day, has_year=bool(vi_date_match.group(3)))

    slash_match = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", normalized)
    if slash_match:
        day = int(slash_match.group(1))
        month = int(slash_match.group(2))
        raw_year = slash_match.group(3)
        year = (2000 + int(raw_year)) if (raw_year and len(raw_year) == 2) else (int(raw_year) if raw_year else ref.year)
        return _calendar_age_minutes(year, month, day, has_year=bool(raw_year))

    en_match_1 = re.search(r"\b([a-z]+)\s+(\d{1,2})(?:[,\s]+(\d{4}))?\b", normalized)
    if en_match_1 and en_match_1.group(1) in _ENGLISH_MONTHS:
        month = _ENGLISH_MONTHS[en_match_1.group(1)]
        day = int(en_match_1.group(2))
        year = int(en_match_1.group(3)) if en_match_1.group(3) else ref.year
        return _calendar_age_minutes(year, month, day, has_year=bool(en_match_1.group(3)))

    en_match_2 = re.search(r"\b(\d{1,2})\s+([a-z]+)(?:[,\s]+(\d{4}))?\b", normalized)
    if en_match_2 and en_match_2.group(2) in _ENGLISH_MONTHS:
        day = int(en_match_2.group(1))
        month = _ENGLISH_MONTHS[en_match_2.group(2)]
        year = int(en_match_2.group(3)) if en_match_2.group(3) else ref.year
        return _calendar_age_minutes(year, month, day, has_year=bool(en_match_2.group(3)))

    return float("inf")


def is_post_within_days(post_time: str, max_days: int = 2, now: datetime | None = None) -> bool:
    """Kiểm tra thời gian đăng bài có nằm trong giới hạn `max_days` ngày gần đây không."""
    raw = (post_time or "").strip().lower()
    if not raw:
        return False

    ref = now or datetime.now()
    normalized = re.sub(r"\s+", " ", raw)

    # Thời gian rất gần (vài giây, phút, giờ, hôm nay)
    if any(
        token in normalized
        for token in ("vừa xong", "just now", "hôm nay", "today", "giây", "sec", "phút", "min", "giờ", "hr", "hrs")
    ):
        return True

    # Dạng viết tắt tiếng Anh: 5m, 12h, 2d, 1w
    short_match = re.fullmatch(r"(\d+)\s*([smhdwy])", normalized)
    if short_match:
        val = int(short_match.group(1))
        unit = short_match.group(2)
        if unit in ("s", "m", "h"):
            return True
        if unit == "d":
            return val <= max_days
        return False

    if "hôm qua" in normalized or "yesterday" in normalized:
        return max_days >= 1

    # Dạng "N ngày" / "N day(s)"
    day_match = re.search(r"(\d+)\s*(?:ngày|days?)\b", normalized)
    if day_match:
        return int(day_match.group(1)) <= max_days

    # Các mốc tương đối lớn hơn ngày: tuần, tháng, năm
    if re.search(r"\b(?:tuần|weeks?|năm|years?)\b", normalized):
        return False
    if re.search(r"^\d+\s*(?:tháng|months?)(?:\s+(?:trước|ago))?$", normalized):
        return False

    # Ngày tuyệt đối tiếng Việt: "28 tháng 11 lúc 14:30", "28 thg 11, 2026"
    vi_date_match = re.search(r"(\d{1,2})\s*(?:tháng|thg)\s*(\d{1,2})(?:[,\s]+(\d{4}))?", normalized)
    if vi_date_match:
        day = int(vi_date_match.group(1))
        month = int(vi_date_match.group(2))
        year = int(vi_date_match.group(3)) if vi_date_match.group(3) else ref.year
        return _check_calendar_date(year, month, day, ref, max_days, has_year=bool(vi_date_match.group(3)))

    # Ngày dạng dd/mm hoặc dd/mm/yyyy
    slash_match = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", normalized)
    if slash_match:
        day = int(slash_match.group(1))
        month = int(slash_match.group(2))
        raw_year = slash_match.group(3)
        year = (2000 + int(raw_year)) if (raw_year and len(raw_year) == 2) else (int(raw_year) if raw_year else ref.year)
        return _check_calendar_date(year, month, day, ref, max_days, has_year=bool(raw_year))

    # Ngày tuyệt đối tiếng Anh: "November 28", "28 Nov 2026"
    en_match_1 = re.search(r"\b([a-z]+)\s+(\d{1,2})(?:[,\s]+(\d{4}))?\b", normalized)
    if en_match_1 and en_match_1.group(1) in _ENGLISH_MONTHS:
        month = _ENGLISH_MONTHS[en_match_1.group(1)]
        day = int(en_match_1.group(2))
        year = int(en_match_1.group(3)) if en_match_1.group(3) else ref.year
        return _check_calendar_date(year, month, day, ref, max_days, has_year=bool(en_match_1.group(3)))

    en_match_2 = re.search(r"\b(\d{1,2})\s+([a-z]+)(?:[,\s]+(\d{4}))?\b", normalized)
    if en_match_2 and en_match_2.group(2) in _ENGLISH_MONTHS:
        day = int(en_match_2.group(1))
        month = _ENGLISH_MONTHS[en_match_2.group(2)]
        year = int(en_match_2.group(3)) if en_match_2.group(3) else ref.year
        return _check_calendar_date(year, month, day, ref, max_days, has_year=bool(en_match_2.group(3)))

    return False


def _check_calendar_date(
    year: int, month: int, day: int, ref: datetime, max_days: int, has_year: bool
) -> bool:
    try:
        post_date = datetime(year, month, day).date()
    except ValueError:
        return False
    ref_date = ref.date()
    if not has_year and post_date > ref_date:
        try:
            post_date = datetime(year - 1, month, day).date()
        except ValueError:
            return False
    delta_days = (ref_date - post_date).days
    return 0 <= delta_days <= max_days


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
    """Nhập văn bản nhanh nhưng tự nhiên (gõ nhanh với câu ngắn, chèn theo đoạn với bài dài)."""
    if not text:
        return
    if len(text) <= 120:
        for ch in text:
            if ch == "\n":
                page.keyboard.press("Shift+Enter")
            else:
                page.keyboard.type(ch, delay=random.randint(15, 40))
        return

    lines = text.split("\n")
    for idx, line in enumerate(lines):
        if line:
            chunk_size = 40
            for start in range(0, len(line), chunk_size):
                page.keyboard.insert_text(line[start : start + chunk_size])
                time.sleep(random.uniform(0.06, 0.16))
        if idx < len(lines) - 1:
            page.keyboard.press("Shift+Enter")
            time.sleep(random.uniform(0.05, 0.12))


class FacebookBrowser:
    """Quản lý phiên trình duyệt và các thao tác quét bài, comment, nhắn tin trên Facebook."""

    def __init__(
        self,
        profile_dir: Path,
        headless: bool = True,
        proxy_server: str | None = None,
        screenshot_path: Path | None = Path("./data/playwright_screen.jpg"),
        enable_screenshot: bool | None = None,
        screenshot_min_interval_sec: float = 8.0,
    ) -> None:
        self.profile_dir = profile_dir
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        self.proxy_server = proxy_server
        self.screenshot_path = screenshot_path
        if enable_screenshot is None:
            default_val = "false" if os.getenv("RENDER") else "true"
            enable_screenshot = os.getenv("ENABLE_SCREENSHOT", default_val).lower() in ("1", "true", "yes")
        self.enable_screenshot = enable_screenshot
        self.screenshot_min_interval_sec = max(0.0, float(screenshot_min_interval_sec))
        self._last_snap_at: float = 0.0
        self._pw = None
        self._browser = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    def _snap(self, force: bool = False) -> None:
        """Chụp khung hình hiện tại của Playwright (có giới hạn tần suất để giảm tải CPU trên Render)."""
        if not self.enable_screenshot or not self.screenshot_path or self.page is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_snap_at) < self.screenshot_min_interval_sec:
            return
        try:
            self.screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.screenshot_path.with_suffix(".tmp.jpg")
            self.page.screenshot(path=str(tmp_path), type="jpeg", quality=55)
            os.replace(tmp_path, self.screenshot_path)
            self._last_snap_at = now
        except Exception:
            pass

    def __enter__(self) -> "FacebookBrowser":
        self._pw = sync_playwright().start()
        chromium_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
            "--disable-accelerated-2d-canvas",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-ipc-flooding-protection",
            "--disable-sync",
            "--mute-audio",
            "--no-first-run",
            "--no-zygote",
            "--renderer-process-limit=1",
            "--js-flags=--max-old-space-size=128",
            "--disable-features=Translate,BackForwardCache,AcceptCHFrame,MediaRouter,OptimizationHints",
        ]
        viewport = {"width": 960, "height": 640} if self.headless else {"width": 1366, "height": 860}
        has_env_cookies = bool(os.getenv("FB_COOKIES_B64", "").strip() or os.getenv("FB_COOKIES_JSON", "").strip())

        # Nếu môi trường (như Hugging Face Gradio Space) cài sẵn system chromium thay vì playwright install
        sys_chromium: str | None = None
        if not os.path.isdir("/ms-playwright") and not os.path.isdir(os.path.expanduser("~/.cache/ms-playwright")):
            for cand in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    sys_chromium = cand
                    break

        # Khi chạy headless kèm FB_COOKIES env (Render/Docker/HF), dùng ephemeral context nhẹ RAM hơn nhiều so với persistent profile
        if self.headless and has_env_cookies:
            launch_opts: dict = {"headless": True, "args": chromium_args}
            if sys_chromium:
                launch_opts["executable_path"] = sys_chromium
            if self.proxy_server:
                launch_opts["proxy"] = {"server": self.proxy_server}
            self._browser = self._pw.chromium.launch(**launch_opts)
            self.context = self._browser.new_context(viewport=viewport, locale="vi-VN")
        else:
            launch_kwargs: dict = {
                "user_data_dir": str(self.profile_dir),
                "headless": self.headless,
                "viewport": viewport,
                "locale": "vi-VN",
                "args": chromium_args,
            }
            if sys_chromium:
                launch_kwargs["executable_path"] = sys_chromium
            if self.proxy_server:
                launch_kwargs["proxy"] = {"server": self.proxy_server}
            self.context = self._pw.chromium.launch_persistent_context(**launch_kwargs)

        self._inject_cookies_from_env()
        # Chặn tải ảnh/video/audio/font & telemetry nặng khi chạy headless để tránh hết RAM 512MB trên Render Free
        blocked_types = ("image", "media", "font") if self.headless else ("media", "font")

        def _route_filter(route) -> None:
            req = route.request
            if req.resource_type in blocked_types:
                route.abort()
                return
            url_low = req.url.lower()
            if "/ajax/bz" in url_low or "logging_client_events" in url_low:
                route.abort()
                return
            route.continue_()

        self.context.route("**/*", _route_filter)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.set_default_timeout(30000)
        self.page.set_default_navigation_timeout(60000)
        return self

    def _inject_cookies_from_env(self) -> None:
        """Tự động nạp cookie Facebook từ biến môi trường FB_COOKIES_B64 hoặc FB_COOKIES_JSON (dùng cho Render/Docker)."""
        if self.context is None:
            return
        raw_b64 = os.getenv("FB_COOKIES_B64", "").strip()
        raw_json = os.getenv("FB_COOKIES_JSON", "").strip()
        if not raw_b64 and not raw_json:
            return

        try:
            if raw_b64:
                decoded = base64.b64decode(raw_b64).decode("utf-8")
                cookies = json.loads(decoded)
            else:
                cookies = json.loads(raw_json)
            if not isinstance(cookies, list):
                logger.warning("FB_COOKIES phải là một mảng JSON các cookie.")
                return

            normalized: list[dict] = []
            same_site_map = {
                "strict": "Strict",
                "lax": "Lax",
                "none": "None",
                "no_restriction": "None",
                "unspecified": "Lax",
            }
            for c in cookies:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                value = str(c.get("value") or "")
                domain = str(c.get("domain") or ".facebook.com").strip()
                if not name:
                    continue
                item: dict = {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": str(c.get("path") or "/"),
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": bool(c.get("secure", True)),
                }
                exp = c.get("expires") if c.get("expires") is not None else c.get("expirationDate")
                if exp is not None:
                    try:
                        exp_num = float(exp)
                        if exp_num > 0:
                            item["expires"] = exp_num
                    except (TypeError, ValueError):
                        pass
                raw_ss = str(c.get("sameSite") or "").strip().lower()
                if raw_ss in same_site_map:
                    item["sameSite"] = same_site_map[raw_ss]
                normalized.append(item)

            if normalized:
                self.context.add_cookies(normalized)
                logger.info("Đã nạp %d cookie Facebook từ biến môi trường.", len(normalized))
        except Exception as exc:
            logger.warning("Không thể nạp cookie Facebook từ biến môi trường: %s", exc)

    def export_facebook_cookies_b64(self) -> str:
        """Xuất toàn bộ cookie facebook.com từ profile hiện tại ra chuỗi base64 để dán vào Render."""
        assert self.context is not None
        cookies = self.context.cookies(["https://www.facebook.com", "https://mbasic.facebook.com"])
        fb_cookies = [c for c in cookies if "facebook.com" in str(c.get("domain") or "")]
        payload = json.dumps(fb_cookies, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(payload).decode("ascii")

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.context:
            try:
                self.context.close()
            except Exception:
                pass
            self.context = None
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def ensure_logged_in(self) -> bool:
        """Kiểm tra trạng thái đăng nhập Facebook (tăng timeout & thử lại cho server yếu như Render Free)."""
        assert self.page is not None
        last_err: Exception | None = None
        for attempt in range(1, 3):
            try:
                # Dùng trang /settings (nhẹ hơn News Feed rất nhiều) để kiểm tra đăng nhập, tránh tràn RAM 512MB
                self.page.goto(
                    "https://www.facebook.com/settings",
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                last_err = None
                break
            except PlaywrightTimeoutError as exc:
                last_err = exc
                logger.warning("Tải trang kiểm tra đăng nhập Facebook bị chậm (lần %d/2): %s", attempt, exc)
                human_sleep(2.0, 4.0)
        if last_err is not None:
            raise last_err

        human_sleep(2.5, 4.5)
        self._snap()

        current_url = (self.page.url or "").lower()
        if "checkpoint" in current_url or "login" in current_url:
            logger.warning("Facebook chuyển hướng sang trang kiểm tra/đăng nhập: %s", self.page.url)
            return False
        if self.page.locator('input[name="email"]').count() > 0:
            logger.warning("Phát hiện ô nhập email đăng nhập tại URL: %s", self.page.url)
            return False
        return True

    def search_groups_by_keyword(self, keyword: str, max_groups: int = 25) -> list[str]:
        """Tìm kiếm danh sách URL Group Facebook theo từ khóa (tối đa `max_groups` group)."""
        assert self.page is not None
        search_url = f"https://www.facebook.com/search/groups/?q={quote_plus(keyword)}"
        self.page.goto(search_url, wait_until="domcontentloaded")
        human_sleep(3.0, 5.0)
        self._snap()

        found: list[str] = []
        seen: set[str] = set()
        no_new_rounds = 0
        max_scrolls = max(6, (max_groups // 3) + 2)

        for scroll_idx in range(max_scrolls + 1):
            raw_links = self.page.evaluate(
                """() => {
                    const anchors = Array.from(document.querySelectorAll('a[href*="/groups/"]'));
                    return anchors.map(a => a.href.split('?')[0]);
                }"""
            )
            added = 0
            for href in raw_links:
                m = re.match(r"^https?://(?:www\.)?facebook\.com/groups/([^/]+)/?$", href)
                if not m:
                    continue
                slug = m.group(1).lower()
                if slug in _GROUP_EXCLUDED_SLUGS:
                    continue
                clean_url = f"https://www.facebook.com/groups/{m.group(1)}"
                if clean_url not in seen:
                    seen.add(clean_url)
                    found.append(clean_url)
                    added += 1
                if len(found) >= max_groups:
                    return found

            if scroll_idx >= max_scrolls:
                break

            no_new_rounds = 0 if added > 0 else no_new_rounds + 1
            if no_new_rounds >= 3:
                break

            self.page.mouse.wheel(0, random.randint(650, 1050))
            human_sleep(1.5, 2.8)

        return found

    def scrape_group_posts(
        self, group_url: str, max_posts: int = 8, max_age_days: int = 2
    ) -> list[ScrapedPost]:
        """Mở Group (ưu tiên bài mới nhất) và trích xuất các bài viết trong `max_age_days` ngày gần nhất."""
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
            max_posts * 2,
        )

        seen: set[str] = set()
        posts: list[ScrapedPost] = []
        for item in raw_posts:
            url = item["post_url"]
            if url in seen:
                continue
            seen.add(url)
            post_time = item.get("post_time", "")
            if max_age_days >= 0 and not is_post_within_days(post_time, max_days=max_age_days):
                continue
            posts.append(
                ScrapedPost(
                    post_url=url,
                    author_name=item["author_name"],
                    author_profile_url=item["author_profile_url"],
                    content=item["content"],
                    post_time=post_time,
                )
            )
            if len(posts) >= max_posts:
                break
        return posts

    def _try_join_group(self) -> bool:
        """Tìm và bấm nút Tham gia group nếu tài khoản chưa tham gia."""
        assert self.page is not None
        join_pattern = re.compile(r"^(Tham gia( nhóm)?|Join( group)?)$", re.I)
        candidates = [
            self.page.get_by_role("button", name=join_pattern).first,
            self.page.locator(
                'div[role="button"]:text-is("Tham gia"), '
                'div[role="button"]:text-is("Tham gia nhóm"), '
                'div[role="button"]:text-is("Join group"), '
                'div[role="button"]:text-is("Join")'
            ).first,
        ]
        for btn in candidates:
            try:
                if btn.is_visible(timeout=1500):
                    btn_text = (btn.inner_text() or "").strip()
                    if not btn_text or len(btn_text) > 25 or any(
                        skip in btn_text.lower()
                        for skip in ("đã tham gia", "joined", "hủy", "cancel", "ẩn danh", "anonymous")
                    ):
                        continue
                    btn.scroll_into_view_if_needed()
                    btn.click()
                    logger.info("Đã bấm nút '%s' để tham gia group tại %s", btn_text, self.page.url)
                    human_sleep(2.0, 3.5)
                    self._snap()
                    # Nếu hiện popup câu hỏi duyệt thành viên, đóng nhẹ để tránh kẹt luồng
                    question_dialog = self.page.locator(
                        'div[role="dialog"]:has-text("Trả lời câu hỏi"), '
                        'div[role="dialog"]:has-text("Answer questions")'
                    ).first
                    if question_dialog.is_visible(timeout=1500):
                        logger.info("Group yêu cầu trả lời câu hỏi duyệt thành viên, đóng popup chờ duyệt.")
                        self.page.keyboard.press("Escape")
                        human_sleep(0.8, 1.5)
                    else:
                        # Tải lại trang để mở ô bình luận nếu group duyệt tự động
                        self.page.reload(wait_until="domcontentloaded")
                        human_sleep(2.0, 3.5)
                    return True
            except Exception:
                continue
        return False

    def _find_comment_box(self, timeout_ms: int = 12000) -> Locator | None:
        """Tìm ô nhập bình luận chính của bài viết (ưu tiên tránh ô trả lời comment con)."""
        assert self.page is not None
        primary = self.page.locator(
            'div[role="textbox"][aria-label*="Viết bình luận" i], '
            'div[role="textbox"][aria-label*="Bình luận dưới tên" i], '
            'div[role="textbox"][aria-label*="Write a comment" i], '
            'div[role="textbox"][aria-label*="Comment as" i]'
        ).first
        try:
            primary.wait_for(state="visible", timeout=timeout_ms)
            return primary
        except PlaywrightTimeoutError:
            pass

        # Thử bấm nút "Bình luận" hoặc cuộn xuống để kích hoạt ô bình luận
        try:
            comment_btn = self.page.locator(
                'div[role="button"][aria-label*="Bình luận" i], '
                'div[role="button"][aria-label*="Leave a comment" i], '
                'div[role="button"][aria-label*="Comment" i]'
            ).first
            if comment_btn.is_visible(timeout=2000):
                comment_btn.click()
                human_sleep(1.5, 2.5)
            else:
                self.page.mouse.wheel(0, 650)
                human_sleep(1.5, 2.5)
        except Exception:
            pass

        try:
            primary.wait_for(state="visible", timeout=5000)
            return primary
        except PlaywrightTimeoutError:
            pass

        fallback = self.page.locator(
            'div[role="textbox"][aria-label*="bình luận" i], '
            'div[role="textbox"][aria-label*="comment" i], '
            'div[role="textbox"][contenteditable="true"]:not([aria-label*="Tìm kiếm" i]):not([aria-label*="Search" i])'
        ).first
        try:
            fallback.wait_for(state="visible", timeout=3500)
            return fallback
        except PlaywrightTimeoutError:
            return None

    def comment_on_post(self, post_url: str, comment_text: str) -> bool:
        """Mở bài viết và gửi bình luận (tự bấm Tham gia group nếu chưa tham gia)."""
        assert self.page is not None
        try:
            logger.info("Đang mở bài viết để bình luận: %s", post_url)
            self.page.goto(post_url, wait_until="domcontentloaded", timeout=60000)
            human_sleep(3.5, 5.5)
            self._snap()

            current_url = (self.page.url or "").lower()
            if "login" in current_url or "checkpoint" in current_url:
                logger.error(
                    "Facebook chuyển hướng sang trang đăng nhập/checkpoint khi mở bài (%s) -> cần cập nhật FB_COOKIES_B64.",
                    self.page.url,
                )
                self._snap(force=True)
                return False

            comment_box = self._find_comment_box(timeout_ms=12000)
            if comment_box is None:
                if self._try_join_group():
                    comment_box = self._find_comment_box(timeout_ms=10000)

            if comment_box is None:
                try:
                    title = self.page.title()
                except Exception:
                    title = ""
                logger.warning(
                    "Không tìm thấy ô bình luận tại %s (URL hiện tại: %s | title: %s — có thể chưa được duyệt vào group hoặc bài viết khóa bình luận).",
                    post_url,
                    self.page.url,
                    title[:80],
                )
                self._snap(force=True)
                return False

            comment_box.scroll_into_view_if_needed()
            comment_box.click()
            human_sleep(0.8, 1.5)

            human_type(self.page, comment_text)
            self._snap()
            human_sleep(0.8, 1.8)
            self.page.keyboard.press("Enter")
            human_sleep(3.0, 5.0)
            self._snap()
            return True
        except PlaywrightTimeoutError as exc:
            logger.warning("Timeout khi bình luận bài %s: %s", post_url, exc)
            self._snap()
            return False
        except Exception as exc:
            logger.warning("Lỗi khi bình luận bài %s: %s", post_url, exc)
            self._snap()
            return False

    def _submit_post_dialog(self, content: str, image_paths: list[str] | None = None) -> bool:
        """Điền nội dung, đính kèm ảnh (nếu có) và bấm Đăng trong hộp thoại tạo bài viết."""
        assert self.page is not None
        dialog = self.page.locator('div[role="dialog"]').last
        dialog.wait_for(state="visible", timeout=10000)

        textbox = dialog.locator('div[role="textbox"][contenteditable="true"]').first
        textbox.wait_for(state="visible", timeout=8000)
        textbox.click()
        human_sleep(0.8, 1.5)
        human_type(self.page, content)
        human_sleep(1.0, 2.0)

        valid_images = [p.strip() for p in (image_paths or []) if p.strip() and Path(p.strip()).is_file()]
        if valid_images:
            try:
                file_input = dialog.locator('input[type="file"]').first
                file_input.set_input_files(valid_images)
                human_sleep(2.5, 4.5)
            except Exception as exc:
                logger.warning("Không thể đính kèm ảnh khi đăng bài: %s", exc)

        self._snap()
        post_btn_pattern = re.compile(r"^(Đăng|Post|Gửi|Submit)$", re.I)
        post_btn = dialog.get_by_role("button", name=post_btn_pattern).last
        post_btn.wait_for(state="visible", timeout=8000)
        post_btn.click()
        human_sleep(4.0, 6.0)
        self._snap()
        return True

    def publish_to_profile(self, content: str, image_paths: list[str] | None = None) -> bool:
        """Tự động đăng bài lên trang cá nhân Facebook."""
        assert self.page is not None
        try:
            self.page.goto("https://www.facebook.com/me", wait_until="domcontentloaded")
            human_sleep(2.5, 4.0)
            self._snap()

            triggers = [
                self.page.locator('div[role="button"]:has-text("Bạn đang nghĩ gì")').first,
                self.page.locator('div[role="button"]:has-text("What\'s on your mind")').first,
                self.page.locator('span:has-text("Bạn đang nghĩ gì")').first,
                self.page.locator('span:has-text("What\'s on your mind")').first,
            ]
            clicked = False
            for trig in triggers:
                try:
                    if trig.is_visible(timeout=2500):
                        trig.scroll_into_view_if_needed()
                        trig.click()
                        clicked = True
                        break
                except Exception:
                    continue

            if not clicked:
                logger.warning("Không tìm thấy khung tạo bài viết trên trang cá nhân.")
                return False

            human_sleep(1.5, 2.5)
            ok = self._submit_post_dialog(content, image_paths=image_paths)
            if ok:
                logger.info("Đã đăng bài lên trang cá nhân thành công.")
            return ok
        except PlaywrightTimeoutError as exc:
            logger.warning("Timeout khi đăng bài lên trang cá nhân: %s", exc)
            self._snap()
            return False

    def publish_to_group(
        self, group_url: str, content: str, image_paths: list[str] | None = None
    ) -> bool:
        """Tự động đăng bài vào một Group Facebook."""
        assert self.page is not None
        try:
            self.page.goto(group_url, wait_until="domcontentloaded")
            human_sleep(2.5, 4.0)
            self._snap()

            triggers = [
                self.page.locator('div[role="button"]:has-text("Bạn viết gì đi")').first,
                self.page.locator('div[role="button"]:has-text("Write something")').first,
                self.page.locator('div[role="button"]:has-text("Tạo bài viết")').first,
                self.page.locator('div[role="button"]:has-text("Create post")').first,
                self.page.locator('span:has-text("Bạn viết gì đi")').first,
                self.page.locator('span:has-text("Write something")').first,
            ]

            def _click_composer() -> bool:
                for trig in triggers:
                    try:
                        if trig.is_visible(timeout=2000):
                            trig.scroll_into_view_if_needed()
                            trig.click()
                            return True
                    except Exception:
                        continue
                return False

            if not _click_composer():
                if self._try_join_group():
                    _click_composer()

            if not self.page.locator('div[role="dialog"]').last.is_visible(timeout=2000):
                if not _click_composer():
                    logger.warning("Không tìm thấy khung đăng bài tại group %s (có thể chưa được duyệt vào nhóm).", group_url)
                    self._snap()
                    return False

            human_sleep(1.5, 2.5)
            ok = self._submit_post_dialog(content, image_paths=image_paths)
            if ok:
                logger.info("Đã đăng bài vào group %s thành công.", group_url)
            return ok
        except PlaywrightTimeoutError as exc:
            logger.warning("Timeout khi đăng bài vào group %s: %s", group_url, exc)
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
