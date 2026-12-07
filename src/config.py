"""Cấu hình hệ thống đọc từ biến môi trường (.env)."""

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    """Thông số cấu hình cho bot tìm kiếm và tư vấn khách hàng Facebook."""

    gemini_api_key: str
    gemini_api_keys: list[str]
    gemini_model: str
    gemini_models: list[str]
    group_urls: list[str]
    group_urls_file: Path
    group_search_keywords: list[str]
    skip_group_search: bool
    max_groups_per_keyword: int
    max_post_age_days: int
    max_comments_per_day: int
    max_comments_per_window: int
    comment_window_hours: float
    max_dms_per_day: int
    comment_delay_min_sec: int
    comment_delay_max_sec: int
    scan_interval_min_sec: int
    scan_interval_max_sec: int
    cycle_interval_sec: int
    lead_pool_max_hours: float
    headless: bool
    use_http_scraper: bool
    enable_screenshot: bool
    screenshot_min_interval_sec: float
    group_cache_hours: float
    browser_profile_dir: Path
    database_url: str
    pricing_rules_path: Path
    report_path: Path
    proxy_server: str | None


def load_settings() -> Settings:
    """Nạp cấu hình từ biến môi trường và chuẩn hóa đường dẫn."""
    raw_groups = os.getenv("GROUP_URLS", "")
    group_urls = [u.strip() for u in raw_groups.split(",") if u.strip()]

    group_urls_file = Path(os.getenv("GROUP_URLS_FILE", "./link_group.txt"))
    file_groups: list[str] = []
    if group_urls_file.is_file():
        for line in group_urls_file.read_text(encoding="utf-8").splitlines():
            url = line.strip()
            if url and not url.startswith("#"):
                file_groups.append(url)
    for url in file_groups:
        if url not in group_urls:
            group_urls.append(url)

    raw_keywords = os.getenv("GROUP_SEARCH_KEYWORDS", "")
    group_search_keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]

    # Mặc định bỏ qua bước tìm group theo từ khóa nếu đã có sẵn danh sách link group trong link_group.txt / GROUP_URLS
    default_skip_search = "true" if group_urls else "false"
    skip_group_search = os.getenv("SKIP_GROUP_SEARCH", default_skip_search).lower() in ("1", "true", "yes")

    proxy = os.getenv("PROXY_SERVER", "").strip() or None

    raw_keys = os.getenv("GEMINI_API_KEYS", "")
    single_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_api_keys = [k.strip() for k in raw_keys.replace("\n", ",").split(",") if k.strip()]
    if single_key and single_key not in gemini_api_keys:
        gemini_api_keys.insert(0, single_key)

    single_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    raw_models = os.getenv("GEMINI_MODELS", "")
    gemini_models = [m.strip() for m in raw_models.replace("\n", ",").split(",") if m.strip()]
    if not gemini_models:
        gemini_models = [
            "gemini-3.5-flash-lite",
            "gemini-3.5-flash",
            "gemini-3.6-flash",
            "gemini-flash-lite-latest",
            single_model,
        ]
        # Loại bỏ trùng lặp nhưng giữ nguyên thứ tự
        gemini_models = list(dict.fromkeys(m for m in gemini_models if m))

    default_screenshot = "false" if os.getenv("RENDER") else "true"
    enable_screenshot = os.getenv("ENABLE_SCREENSHOT", default_screenshot).lower() in ("1", "true", "yes")

    return Settings(
        gemini_api_key=gemini_api_keys[0] if gemini_api_keys else "",
        gemini_api_keys=gemini_api_keys,
        gemini_model=gemini_models[0] if gemini_models else single_model,
        gemini_models=gemini_models,
        group_urls=group_urls,
        group_urls_file=group_urls_file,
        group_search_keywords=group_search_keywords,
        skip_group_search=skip_group_search,
        max_groups_per_keyword=int(os.getenv("MAX_GROUPS_PER_KEYWORD", "25")),
        max_post_age_days=int(os.getenv("MAX_POST_AGE_DAYS", "2")),
        max_comments_per_day=int(os.getenv("MAX_COMMENTS_PER_DAY", "10")),
        max_comments_per_window=int(os.getenv("MAX_COMMENTS_PER_WINDOW", "3")),
        comment_window_hours=float(os.getenv("COMMENT_WINDOW_HOURS", "2")),
        max_dms_per_day=int(os.getenv("MAX_DMS_PER_DAY", "8")),
        comment_delay_min_sec=int(os.getenv("COMMENT_DELAY_MIN_SEC", "1800")),
        comment_delay_max_sec=int(os.getenv("COMMENT_DELAY_MAX_SEC", "3600")),
        scan_interval_min_sec=int(os.getenv("SCAN_INTERVAL_MIN_SEC", "600")),
        scan_interval_max_sec=int(os.getenv("SCAN_INTERVAL_MAX_SEC", "1200")),
        cycle_interval_sec=int(os.getenv("CYCLE_INTERVAL_SEC", "1800")),
        lead_pool_max_hours=float(os.getenv("LEAD_POOL_MAX_HOURS", "2")),
        headless=os.getenv("HEADLESS", "true").lower() in ("1", "true", "yes"),
        use_http_scraper=os.getenv("USE_HTTP_SCRAPER", "true").lower() in ("1", "true", "yes"),
        enable_screenshot=enable_screenshot,
        screenshot_min_interval_sec=float(os.getenv("SCREENSHOT_MIN_INTERVAL_SEC", "8")),
        group_cache_hours=float(os.getenv("GROUP_CACHE_HOURS", "24")),
        browser_profile_dir=Path(os.getenv("BROWSER_PROFILE_DIR", "./data/browser_profile")),
        database_url=os.getenv("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/fb_lead_bot").strip(),
        pricing_rules_path=Path(os.getenv("PRICING_RULES_PATH", "./pricing_rules.txt")),
        report_path=Path(os.getenv("REPORT_PATH", "./commented_posts_report.docx")),
        proxy_server=proxy,
    )
