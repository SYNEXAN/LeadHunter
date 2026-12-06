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
    group_search_keywords: list[str]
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
    browser_profile_dir: Path
    database_url: str
    pricing_rules_path: Path
    report_path: Path
    proxy_server: str | None


def load_settings() -> Settings:
    """Nạp cấu hình từ biến môi trường và chuẩn hóa đường dẫn."""
    raw_groups = os.getenv("GROUP_URLS", "")
    group_urls = [u.strip() for u in raw_groups.split(",") if u.strip()]

    raw_keywords = os.getenv("GROUP_SEARCH_KEYWORDS", "")
    group_search_keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]

    proxy = os.getenv("PROXY_SERVER", "").strip() or None

    raw_keys = os.getenv("GEMINI_API_KEYS", "")
    single_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_api_keys = [k.strip() for k in raw_keys.replace("\n", ",").split(",") if k.strip()]
    if single_key and single_key not in gemini_api_keys:
        gemini_api_keys.insert(0, single_key)

    single_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
    raw_models = os.getenv("GEMINI_MODELS", "")
    gemini_models = [m.strip() for m in raw_models.replace("\n", ",").split(",") if m.strip()]
    if not gemini_models:
        gemini_models = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-2.5-flash-lite",
            single_model,
            "gemini-3-flash",
        ]
        # Loại bỏ trùng lặp nhưng giữ nguyên thứ tự
        gemini_models = list(dict.fromkeys(m for m in gemini_models if m))

    return Settings(
        gemini_api_key=gemini_api_keys[0] if gemini_api_keys else "",
        gemini_api_keys=gemini_api_keys,
        gemini_model=gemini_models[0] if gemini_models else single_model,
        gemini_models=gemini_models,
        group_urls=group_urls,
        group_search_keywords=group_search_keywords,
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
        browser_profile_dir=Path(os.getenv("BROWSER_PROFILE_DIR", "./data/browser_profile")),
        database_url=os.getenv("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/fb_lead_bot").strip(),
        pricing_rules_path=Path(os.getenv("PRICING_RULES_PATH", "./pricing_rules.txt")),
        report_path=Path(os.getenv("REPORT_PATH", "./commented_posts_report.docx")),
        proxy_server=proxy,
    )
