"""Điểm khởi chạy chính của Facebook Lead Bot (chạy 24/7 hoặc chế độ --login)."""

import argparse
import json
import logging
import random
import time
from datetime import datetime
from src.ai_agent import GeminiLeadAgent, LeadAnalysis
from src.config import load_settings
from src.db import LeadDatabase
from src.fb_browser import FacebookBrowser, ScrapedPost, estimate_post_age_minutes, human_sleep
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


def process_publish_queue(
    fb: FacebookBrowser,
    db: LeadDatabase,
    delay_min: int = 120,
    delay_max: int = 240,
) -> int:
    """Xử lý hàng đợi tự động đăng bài lên trang cá nhân và các group."""
    tasks = db.get_pending_publish_tasks(limit=20)
    if not tasks:
        return 0

    logger.info("Phát hiện %d tác vụ đăng bài đang chờ...", len(tasks))
    published_count = 0
    posted_in_run: set[str] = set()
    first_post = True

    def _sleep_between_posts() -> None:
        nonlocal first_post
        if first_post:
            first_post = False
            return
        wait_sec = random.randint(delay_min, delay_max)
        logger.info("Giãn cách đăng bài: chờ %d giây trước bài tiếp theo...", wait_sec)
        time.sleep(wait_sec)

    for task in tasks:
        task_id = int(task["id"])
        target_type = str(task["target_type"])
        target_url = str(task["target_url"])
        content = str(task["content"])
        max_groups = int(task.get("max_groups") or 5)
        try:
            image_paths = json.loads(task.get("image_paths") or "[]")
            if not isinstance(image_paths, list):
                image_paths = []
        except Exception:
            image_paths = []

        try:
            if target_type == "keyword":
                logger.info("Đang tìm tối đa %d group theo từ khóa: '%s'...", max_groups, target_url)
                found_groups = fb.search_groups_by_keyword(target_url, max_groups=max_groups)
                if not found_groups:
                    db.mark_publish_task_failed(
                        task_id,
                        f"Không tìm thấy group nào cho từ khóa '{target_url}'.",
                    )
                    continue

                logger.info("Tìm thấy %d group cho từ khóa '%s'. Bắt đầu đăng bài...", len(found_groups), target_url)
                ok_in_kw = 0
                for g_url in found_groups:
                    if g_url in posted_in_run:
                        continue
                    _sleep_between_posts()
                    if fb.publish_to_group(g_url, content, image_paths=image_paths):
                        ok_in_kw += 1
                        published_count += 1
                        posted_in_run.add(g_url)

                if ok_in_kw > 0:
                    db.mark_publish_task_done(
                        task_id,
                        note=f"Từ khóa '{target_url}': đã đăng {ok_in_kw}/{len(found_groups)} group",
                    )
                else:
                    db.mark_publish_task_failed(
                        task_id,
                        f"Tìm thấy {len(found_groups)} group cho '{target_url}' nhưng không đăng được bài nào.",
                    )
                continue

            _sleep_between_posts()
            if target_type == "profile":
                ok = fb.publish_to_profile(content, image_paths=image_paths)
            else:
                ok = fb.publish_to_group(target_url, content, image_paths=image_paths)

            if ok:
                db.mark_publish_task_done(task_id)
                published_count += 1
                posted_in_run.add(target_url)
            else:
                db.mark_publish_task_failed(
                    task_id,
                    "Không tìm thấy khung đăng bài (có thể chưa được duyệt vào group hoặc giao diện thay đổi).",
                )
        except Exception as exc:
            logger.warning("Lỗi khi đăng bài #%d (%s): %s", task_id, target_url, exc)
            db.mark_publish_task_failed(task_id, str(exc))

    return published_count


def run_publish_once() -> None:
    """Chạy 1 lượt đăng các bài đang chờ trong hàng đợi rồi thoát."""
    settings = load_settings()
    db = LeadDatabase(settings.database_url)
    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=settings.headless,
        proxy_server=settings.proxy_server,
    ) as fb:
        if not fb.ensure_logged_in():
            logger.error("Chưa đăng nhập Facebook! Hãy chạy `python -m src.main --login` trước.")
            return
        count = process_publish_queue(fb, db)
        logger.info("Hoàn tất lượt đăng bài: đã đăng thành công %d bài.", count)


def run_bot_loop() -> None:
    """Vòng lặp chính chạy 24/7: Quét Group -> Phân loại AI -> Comment -> Nhắn tin -> Trả lời Messenger."""
    settings = load_settings()
    if not settings.gemini_api_keys:
        raise RuntimeError("Thiếu GEMINI_API_KEY hoặc GEMINI_API_KEYS trong file .env")
    if not settings.group_urls and not settings.group_search_keywords:
        raise RuntimeError("Thiếu cả GROUP_URLS lẫn GROUP_SEARCH_KEYWORDS trong file .env")

    db = LeadDatabase(settings.database_url)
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
                # 0a. Xử lý hàng đợi tự động đăng bài (nếu có)
                process_publish_queue(fb, db)

                # 0b. Tổng hợp danh sách group: cố định + tự tìm theo từ khóa
                target_groups: list[str] = list(settings.group_urls)
                for kw in settings.group_search_keywords:
                    logger.info("Đang tìm group theo từ khóa: '%s'", kw)
                    found = fb.search_groups_by_keyword(kw, max_groups=settings.max_groups_per_keyword)
                    logger.info("Tìm thấy %d group cho từ khóa '%s'", len(found), kw)
                    for g in found:
                        if g not in target_groups:
                            target_groups.append(g)
                    human_sleep(3.0, 6.0)

                # 1. Quét hết các group trong vòng này, lưu DB và gom các LEAD ứng viên
                lead_candidates: list[tuple[ScrapedPost, LeadAnalysis]] = []
                for group_url in target_groups:
                    logger.info("Đang quét group: %s", group_url)
                    posts = fb.scrape_group_posts(
                        group_url,
                        max_posts=10,
                        max_age_days=settings.max_post_age_days,
                    )
                    logger.info(
                        "Tìm thấy %d bài viết hợp lệ (trong %d ngày gần nhất).",
                        len(posts),
                        settings.max_post_age_days,
                    )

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

                        logger.info(
                            "Phát hiện LEAD mới từ %s (độ phức tạp %d/5): %s",
                            post.author_name,
                            analysis.complexity_score,
                            analysis.reason,
                        )
                        if analysis.comment_text:
                            lead_candidates.append((post, analysis))

                        # Nhắn tin mở đầu nếu chưa từng nhắn cho người này và chưa vượt giới hạn
                        _, dms_today = db.get_today_counts()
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
                                    post_url=post.post_url,
                                )
                                logger.info("Đã gửi DM mở đầu cho: %s", post.author_name)
                            human_sleep(15, 35)

                # 1b. Sắp xếp các LEAD: ưu tiên bài vừa mới đăng trước, tiếp theo là yêu cầu ít/dễ làm
                if lead_candidates:
                    now_ref = datetime.now()
                    lead_candidates.sort(
                        key=lambda item: (
                            estimate_post_age_minutes(item[0].post_time, now=now_ref),
                            item[1].complexity_score,
                            len(item[0].content or ""),
                        )
                    )
                    comments_today, _ = db.get_today_counts()
                    comments_in_window = db.get_recent_comments_count(hours=settings.comment_window_hours)
                    remaining_today = max(0, settings.max_comments_per_day - comments_today)
                    remaining_window = max(0, settings.max_comments_per_window - comments_in_window)
                    max_to_comment = min(remaining_today, remaining_window)

                    logger.info(
                        "Tổng hợp %d LEAD ứng viên. Đã sắp xếp ưu tiên bài mới đăng nhất -> yêu cầu ít nhất (còn %d/%d lượt trong %.1f giờ gần nhất, %d/%d lượt trong ngày).",
                        len(lead_candidates),
                        remaining_window,
                        settings.max_comments_per_window,
                        settings.comment_window_hours,
                        comments_today,
                        settings.max_comments_per_day,
                    )

                    commented_in_round = 0
                    for post, analysis in lead_candidates:
                        if commented_in_round >= max_to_comment:
                            break

                        last_commented = db.get_last_commented_at()
                        if last_commented is not None:
                            target_delay = random.randint(
                                settings.comment_delay_min_sec,
                                settings.comment_delay_max_sec,
                            )
                            elapsed = (datetime.now() - last_commented).total_seconds()
                            remaining_wait = int(target_delay - elapsed)
                            if remaining_wait > 0:
                                logger.info(
                                    "Giãn cách chống spam: chờ %d giây (~%d phút) trước khi comment bài tiếp theo...",
                                    remaining_wait,
                                    max(1, remaining_wait // 60),
                                )
                                time.sleep(remaining_wait)

                        if fb.comment_on_post(post.post_url, analysis.comment_text):
                            db.mark_commented(
                                post.post_url,
                                comment_text=analysis.comment_text,
                                comment_status="Đã gửi",
                            )
                            commented_in_round += 1
                            logger.info(
                                "Đã comment bài (đăng: %s, độ phức tạp %d/5): %s",
                                post.post_time or "không rõ",
                                analysis.complexity_score,
                                post.post_url,
                            )
                        else:
                            logger.warning("Không comment được bài (%s), chuyển sang ứng viên tiếp theo.", post.post_url)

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
    parser.add_argument(
        "--publish-once",
        action="store_true",
        help="Đăng các bài đang chờ trong hàng đợi lên trang cá nhân/group rồi thoát.",
    )
    args = parser.parse_args()

    if args.login:
        run_login_mode()
    elif args.publish_once:
        run_publish_once()
    else:
        run_bot_loop()


if __name__ == "__main__":
    main()
