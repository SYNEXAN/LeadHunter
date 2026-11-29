"""Điểm khởi chạy chính của Facebook Lead Bot (chạy 24/7 hoặc chế độ --login)."""

import argparse
import logging
import random
import time
from src.ai_agent import GeminiLeadAgent
from src.config import load_settings
from src.db import LeadDatabase
from src.fb_browser import FacebookBrowser, human_sleep
from src.report import export_commented_posts_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("fb-lead-bot")


def run_login_mode() -> None:
    """Mở trình duyệt có giao diện để người dùng đăng nhập Facebook lần đầu và lưu cookie."""
    settings = load_settings()
    logger.info("Mở trình duyệt để đăng nhập Facebook. Profile lưu tại: %s", settings.browser_profile_dir)
    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=False,
        proxy_server=settings.proxy_server,
    ) as fb:
        fb.page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
        input(">>> Hãy đăng nhập Facebook trên cửa sổ trình duyệt vừa mở, sau đó nhấn Enter tại đây để lưu và thoát...")
        logger.info("Đã lưu phiên đăng nhập thành công!")


def run_bot_loop() -> None:
    """Vòng lặp chính chạy 24/7: Quét Group -> Phân loại AI -> Comment -> Nhắn tin -> Trả lời Messenger."""
    settings = load_settings()
    if not settings.gemini_api_keys:
        raise RuntimeError("Thiếu GEMINI_API_KEY hoặc GEMINI_API_KEYS trong file .env")
    if not settings.group_urls and not settings.group_search_keywords:
        raise RuntimeError("Thiếu cả GROUP_URLS lẫn GROUP_SEARCH_KEYWORDS trong file .env")

    db = LeadDatabase(settings.db_path)
    agent = GeminiLeadAgent(
        api_keys=settings.gemini_api_keys,
        models=settings.gemini_models,
        pricing_rules_path=settings.pricing_rules_path,
    )

    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=settings.headless,
        proxy_server=settings.proxy_server,
    ) as fb:
        if not fb.ensure_logged_in():
            logger.error("Chưa đăng nhập Facebook! Hãy chạy `python -m src.main --login` trước.")
            return

        logger.info(
            "Đăng nhập hợp lệ. Theo dõi %d group cố định và %d từ khóa tìm kiếm...",
            len(settings.group_urls),
            len(settings.group_search_keywords),
        )

        while True:
            try:
                # 0. Tổng hợp danh sách group: cố định + tự tìm theo từ khóa
                target_groups: list[str] = list(settings.group_urls)
                for kw in settings.group_search_keywords:
                    logger.info("Đang tìm group theo từ khóa: '%s'", kw)
                    found = fb.search_groups_by_keyword(kw, max_groups=settings.max_groups_per_keyword)
                    logger.info("Tìm thấy %d group cho từ khóa '%s'", len(found), kw)
                    for g in found:
                        if g not in target_groups:
                            target_groups.append(g)
                    human_sleep(3.0, 6.0)

                # 1. Quét từng group và xử lý bài mới
                for group_url in target_groups:
                    logger.info("Đang quét group: %s", group_url)
                    posts = fb.scrape_group_posts(group_url, max_posts=8)
                    logger.info("Tìm thấy %d bài viết trên feed.", len(posts))

                    for post in posts:
                        if db.is_post_seen(post.post_url):
                            continue

                        analysis = agent.analyze_post(post.author_name, post.content)
                        db.save_post(
                            post_url=post.post_url,
                            group_url=group_url,
                            author_name=post.author_name,
                            author_profile_url=post.author_profile_url,
                            content=post.content,
                            is_lead=analysis.is_lead,
                            reason=analysis.reason,
                            post_time=post.post_time,
                        )

                        if not analysis.is_lead:
                            logger.info("Bỏ qua bài (%s): %s", post.post_url, analysis.reason)
                            continue

                        logger.info("Phát hiện LEAD mới từ %s: %s", post.author_name, analysis.reason)
                        comments_today, dms_today = db.get_today_counts()

                        # Comment bài viết nếu chưa vượt giới hạn ngày
                        if comments_today < settings.max_comments_per_day and analysis.comment_text:
                            if fb.comment_on_post(post.post_url, analysis.comment_text):
                                db.mark_commented(
                                    post.post_url,
                                    comment_text=analysis.comment_text,
                                    comment_status="Đã gửi",
                                )
                                logger.info("Đã comment bài: %s", post.post_url)
                            human_sleep(settings.comment_delay_min_sec, settings.comment_delay_max_sec)

                        # Nhắn tin mở đầu nếu chưa từng nhắn cho người này và chưa vượt giới hạn
                        if (
                            dms_today < settings.max_dms_per_day
                            and analysis.dm_opening
                            and not db.is_author_messaged(post.author_profile_url)
                        ):
                            if fb.send_direct_message(post.author_profile_url, analysis.dm_opening):
                                db.mark_dm_sent(post.post_url)
                                db.append_message(
                                    post.author_profile_url,
                                    post.author_name,
                                    "assistant",
                                    analysis.dm_opening,
                                )
                                logger.info("Đã gửi DM mở đầu cho: %s", post.author_name)
                            human_sleep(15, 35)

                # 2. Kiểm tra tin nhắn phản hồi trên Messenger để lấy yêu cầu & báo giá
                def handle_reply(author_name: str, latest_msg: str) -> str | None:
                    profile_url = db.get_profile_by_name(author_name)
                    if not profile_url:
                        return None
                    last_recorded = db.get_last_recorded_message(profile_url)
                    if last_recorded == latest_msg:
                        # Tin nhắn cuối vẫn là tin đã xử lý (hoặc tin của chính bot)
                        return None

                    history = db.get_conversation_history(profile_url)
                    db.append_message(profile_url, author_name, "user", latest_msg)
                    plan = agent.generate_messenger_reply(author_name, history, latest_msg)
                    if not plan.should_reply or not plan.reply_text:
                        return None

                    db.append_message(profile_url, author_name, "assistant", plan.reply_text)
                    logger.info("Đã trả lời Messenger cho %s", author_name)
                    return plan.reply_text

                active_names = db.get_active_lead_names()
                fb.check_and_reply_messenger(active_names, handle_reply)

                export_commented_posts_report(db, settings.report_path)
                logger.info("Đã cập nhật báo cáo: %s", settings.report_path)

            except Exception as exc:
                logger.exception("Lỗi trong vòng lặp chính: %s", exc)

            wait_sec = random.randint(settings.scan_interval_min_sec, settings.scan_interval_max_sec)
            logger.info("Nghỉ %d giây trước vòng quét tiếp theo...", wait_sec)
            time.sleep(wait_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="Facebook Lead Finder & Auto Quote Bot")
    parser.add_argument(
        "--login",
        action="store_true",
        help="Mở trình duyệt có giao diện để đăng nhập Facebook và lưu profile.",
    )
    args = parser.parse_args()

    if args.login:
        run_login_mode()
    else:
        run_bot_loop()


if __name__ == "__main__":
    main()
