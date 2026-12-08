"""Điểm khởi chạy chính của Facebook Lead Bot (chạy 24/7 hoặc chế độ --login)."""

import argparse
import gc
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from src.ai_agent import GeminiLeadAgent, LeadAnalysis
from src.config import Settings, load_settings
from src.db import LeadDatabase, get_database
from src.fb_browser import FacebookBrowser, ScrapedPost, estimate_post_age_minutes, human_sleep
from src.fb_cdp import FacebookCdpBrowser
from src.fb_http import FacebookHttpScraper
from src.report import export_commented_posts_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("fb-lead-bot")


def run_export_cookies_mode() -> None:
    """Xuất cookie Facebook từ profile cục bộ ra chuỗi base64 (FB_COOKIES_B64) để dán lên Render."""
    settings = load_settings()
    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=True,
        proxy_server=settings.proxy_server,
    ) as fb:
        if not fb.ensure_logged_in():
            logger.error("Profile cục bộ chưa đăng nhập Facebook! Hãy chạy `python -m src.main --login` trước.")
            return
        b64 = fb.export_facebook_cookies_b64()
        print("\n=== Copy dòng dưới đây dán vào Render -> Environment -> FB_COOKIES_B64 ===")
        print(b64)
        print("=== Tuyệt đối KHÔNG commit chuỗi này lên GitHub ===\n")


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
    db = get_database(settings.database_url)
    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=settings.headless,
        proxy_server=settings.proxy_server,
        enable_screenshot=settings.enable_screenshot,
        screenshot_min_interval_sec=settings.screenshot_min_interval_sec,
    ) as fb:
        if not fb.ensure_logged_in():
            logger.error("Chưa đăng nhập Facebook! Hãy chạy `python -m src.main --login` trước.")
            return
        count = process_publish_queue(fb, db)
        logger.info("Hoàn tất lượt đăng bài: đã đăng thành công %d bài.", count)


def score_lead_candidate(
    complexity_score: int,
    post_time: str,
    created_at_iso: str,
    max_post_age_days: int,
    now_utc: datetime,
    now_local: datetime,
) -> tuple[float, float, float, float]:
    """Tính điểm ưu tiên cho 1 bài LEAD.

    - Ưu tiên 1 (yêu cầu đơn giản): tối đa 2.5 điểm (complexity 1/5 -> 2.5đ, 5/5 -> 0đ).
    - Ưu tiên 2 (mới đăng gần đây nhất): tối đa 0.5 điểm (giảm dần theo tuổi bài đăng).
    Trả về: (total_score, simplicity_points, recency_points, effective_age_minutes).
    """
    clamped = max(1, min(5, int(complexity_score or 3)))
    simplicity_points = ((5 - clamped) / 4.0) * 2.5

    elapsed_since_scan_min = 0.0
    if created_at_iso:
        try:
            created_dt = datetime.fromisoformat(created_at_iso)
            elapsed_since_scan_min = max(0.0, (now_utc - created_dt).total_seconds() / 60.0)
        except ValueError:
            elapsed_since_scan_min = 0.0

    scan_ref_local = now_local - timedelta(minutes=elapsed_since_scan_min)
    age_at_scan = estimate_post_age_minutes(post_time or "", now=scan_ref_local)
    max_age_minutes = max(1.0, float(max(1, max_post_age_days)) * 24.0 * 60.0)

    if age_at_scan >= 999_999:
        effective_age_minutes = max_age_minutes
        recency_points = 0.0
    else:
        effective_age_minutes = max(0.0, float(age_at_scan) + elapsed_since_scan_min)
        recency_ratio = max(0.0, 1.0 - (effective_age_minutes / max_age_minutes))
        recency_points = recency_ratio * 0.5

    total_score = simplicity_points + recency_points
    return total_score, simplicity_points, recency_points, effective_age_minutes


def _analyze_and_save_posts(
    db: LeadDatabase,
    agent: GeminiLeadAgent,
    group_url: str,
    posts: list[ScrapedPost],
) -> tuple[int, list[tuple[ScrapedPost, LeadAnalysis]]]:
    """Lọc bài chưa quét, phân tích batch bằng Gemini, lưu DB và trả về (số lead mới, danh sách cần DM)."""
    seen_urls = db.get_seen_post_urls([p.post_url for p in posts])
    unseen_posts = [p for p in posts if p.post_url not in seen_urls]
    if not unseen_posts:
        return 0, []

    analyses = agent.analyze_posts_batch(
        [(p.author_name, p.content) for p in unseen_posts],
        batch_size=6,
    )

    new_leads_count = 0
    dm_candidates: list[tuple[ScrapedPost, LeadAnalysis]] = []
    for post, analysis in zip(unseen_posts, analyses):
        db.save_post(
            post_url=post.post_url,
            group_url=group_url,
            author_name=post.author_name,
            author_profile_url=post.author_profile_url,
            content=post.content,
            is_lead=analysis.is_lead,
            reason=analysis.reason,
            post_time=post.post_time,
            complexity_score=analysis.complexity_score,
            draft_comment_text=analysis.comment_text or "",
        )

        if not analysis.is_lead:
            logger.info("Loại bài không phải Lead (%s): %s", post.post_url, analysis.reason)
            continue

        new_leads_count += 1
        logger.info(
            "Phát hiện LEAD mới từ %s (độ phức tạp %d/5): %s",
            post.author_name,
            analysis.complexity_score,
            analysis.reason,
        )
        if analysis.dm_opening and post.author_profile_url:
            dm_candidates.append((post, analysis))

    return new_leads_count, dm_candidates


def _send_dm_candidates(
    fb: FacebookBrowser,
    db: LeadDatabase,
    settings: Settings,
    dm_candidates: list[tuple[ScrapedPost, LeadAnalysis]],
) -> None:
    """Gửi tin nhắn mở đầu cho các LEAD mới nếu chưa từng nhắn và chưa vượt giới hạn ngày."""
    for post, analysis in dm_candidates:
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


def _comment_top_pending_lead(
    fb: FacebookBrowser,
    db: LeadDatabase,
    settings: Settings,
    new_leads_count: int,
) -> None:
    """Chấm điểm toàn bộ pool LEAD chưa comment và comment ĐÚNG 1 bài cao điểm nhất."""
    pending_leads = db.get_pending_lead_candidates(max_age_hours=settings.lead_pool_max_hours)
    if not pending_leads:
        logger.info(
            "Chưa có bài LEAD nào chưa comment trong %.1f giờ gần nhất.",
            settings.lead_pool_max_hours,
        )
        return

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    now_local = datetime.now()
    scored_leads: list[tuple[float, float, float, float, dict]] = []
    for lead in pending_leads:
        total_score, simp_pts, rec_pts, age_min = score_lead_candidate(
            complexity_score=lead.get("complexity_score", 3),
            post_time=lead.get("post_time") or "",
            created_at_iso=lead.get("created_at") or "",
            max_post_age_days=settings.max_post_age_days,
            now_utc=now_utc,
            now_local=now_local,
        )
        scored_leads.append((total_score, simp_pts, rec_pts, age_min, lead))

    scored_leads.sort(
        key=lambda item: (
            item[0],                                  # Tổng điểm cao nhất trước
            -(item[4].get("complexity_score") or 3),  # Độ phức tạp thấp hơn
            -item[3],                                 # Tuổi bài nhỏ hơn (mới đăng hơn)
            -len(item[4].get("content") or ""),       # Nội dung gọn hơn
        ),
        reverse=True,
    )

    logger.info(
        "Pool LEAD chờ comment (trong %.1f giờ gần nhất): %d bài (mới quét: %d). Chọn 1 bài điểm cao nhất để comment.",
        settings.lead_pool_max_hours,
        len(scored_leads),
        new_leads_count,
    )

    commented_this_cycle = False
    for total_score, simp_pts, rec_pts, age_min, lead in scored_leads:
        post_url = lead["post_url"]
        draft_comment = (lead.get("draft_comment_text") or "").strip()
        if not draft_comment:
            continue

        if fb.comment_on_post(post_url, draft_comment):
            db.mark_commented(
                post_url,
                comment_text=draft_comment,
                comment_status="Đã gửi",
            )
            commented_this_cycle = True
            logger.info(
                "Đã comment bài top 1 [tổng %.3fđ = đơn giản %.3fđ (%d/5) + mới nhất %.3fđ (~%d phút)]: %s",
                total_score,
                simp_pts,
                lead.get("complexity_score") or 3,
                rec_pts,
                int(age_min),
                post_url,
            )
            break
        logger.warning("Không comment được bài (%s), chuyển sang ứng viên điểm cao tiếp theo.", post_url)

    if not commented_this_cycle:
        logger.warning("Không có bài LEAD nào comment thành công trong vòng này.")


def _check_messenger_replies(
    fb: FacebookBrowser,
    db: LeadDatabase,
    agent: GeminiLeadAgent,
) -> None:
    """Kiểm tra tin nhắn phản hồi trên Messenger để lấy yêu cầu & báo giá."""
    active_names = db.get_active_lead_names()
    if not active_names:
        return

    def handle_reply(author_name: str, latest_msg: str) -> str | None:
        profile_url = db.get_profile_by_name(author_name)
        if not profile_url:
            return None
        last_recorded = db.get_last_recorded_message(profile_url)
        if last_recorded == latest_msg:
            return None

        history = db.get_conversation_history(profile_url)
        db.append_message(profile_url, author_name, "user", latest_msg)
        plan = agent.generate_messenger_reply(author_name, history, latest_msg)
        if not plan.should_reply or not plan.reply_text:
            return None

        db.append_message(profile_url, author_name, "assistant", plan.reply_text)
        logger.info("Đã trả lời Messenger cho %s", author_name)
        return plan.reply_text

    fb.check_and_reply_messenger(active_names, handle_reply)


def run_single_cycle(agent: GeminiLeadAgent | None = None) -> bool:
    """Chạy đúng 1 chu kỳ: ưu tiên quét bằng HTTP (curl_cffi) siêu nhẹ, chỉ mở Chromium khi cần tương tác."""
    settings = load_settings()
    if not settings.gemini_api_keys:
        raise RuntimeError("Thiếu GEMINI_API_KEY hoặc GEMINI_API_KEYS trong file .env")
    if not settings.group_urls and not settings.group_search_keywords:
        raise RuntimeError("Thiếu cả GROUP_URLS lẫn GROUP_SEARCH_KEYWORDS trong file .env")

    db = get_database(settings.database_url)
    if agent is None:
        agent = GeminiLeadAgent(
            api_keys=settings.gemini_api_keys,
            models=settings.gemini_models,
            pricing_rules_path=settings.pricing_rules_path,
        )

    # Bước 1 (siêu nhẹ, ~40MB RAM): Thử quét các group cố định bằng HTTP (curl_cffi) trước khi mở Chromium
    scraped_via_http = False
    new_leads_count = 0
    dm_candidates: list[tuple[ScrapedPost, LeadAnalysis]] = []

    if (
        settings.use_http_scraper
        and settings.skip_group_search
        and settings.group_urls
        and FacebookHttpScraper.is_available()
    ):
        http_scraper = FacebookHttpScraper(proxy_server=settings.proxy_server)
        if http_scraper.has_auth_cookies():
            logger.info(
                "Chế độ Hybrid HTTP (curl_cffi): bắt đầu quét %d group cố định không cần mở Chromium...",
                len(settings.group_urls),
            )
            ok_groups = 0
            with http_scraper as scraper:
                for group_url in settings.group_urls:
                    logger.info("[HTTP] Đang quét group: %s", group_url)
                    posts, ok = scraper.scrape_group_posts(
                        group_url,
                        max_posts=10,
                        max_age_days=settings.max_post_age_days,
                    )
                    if not ok:
                        continue
                    ok_groups += 1
                    logger.info(
                        "[HTTP] Tìm thấy %d bài viết hợp lệ (trong %d ngày gần nhất).",
                        len(posts),
                        settings.max_post_age_days,
                    )
                    leads_in_g, dms_in_g = _analyze_and_save_posts(db, agent, group_url, posts)
                    new_leads_count += leads_in_g
                    dm_candidates.extend(dms_in_g)

            if ok_groups > 0:
                scraped_via_http = True
                logger.info(
                    "Hoàn tất quét HTTP (%d/%d group thành công, %d LEAD mới).",
                    ok_groups,
                    len(settings.group_urls),
                    new_leads_count,
                )
            else:
                logger.warning("Quét HTTP không thành công (có thể cookie hết hạn/bị chặn), tự chuyển sang Playwright...")

    # Nếu đã quét xong bằng HTTP, kiểm tra xem chu kỳ này có thực sự cần mở Chromium không
    if scraped_via_http:
        has_publish = bool(db.get_pending_publish_tasks(limit=1))
        has_pending_leads = bool(db.get_pending_lead_candidates(max_age_hours=settings.lead_pool_max_hours))
        has_active_messenger = bool(db.get_active_lead_names())
        need_browser = has_publish or bool(dm_candidates) or has_pending_leads or has_active_messenger

        if not need_browser:
            export_commented_posts_report(db, settings.report_path)
            logger.info("Không có tác vụ comment/DM/đăng bài trong chu kỳ này -> bỏ qua mở Chromium (tiết kiệm tối đa RAM/CPU).")
            return True

        # Ưu tiên dùng CDP trực tiếp siêu nhẹ (bỏ Playwright Node.js driver ~126MB RAM) cho comment & DM trên Render/headless
        used_cdp = False
        if settings.headless and (has_pending_leads or dm_candidates) and FacebookCdpBrowser.is_available():
            logger.info(
                "Cần tương tác (comment=%s, dm=%d) -> dọn RAM và mở Chromium CDP siêu nhẹ (không dùng Node.js driver)...",
                has_pending_leads,
                len(dm_candidates),
            )
            gc.collect()
            try:
                with FacebookCdpBrowser(
                    proxy_server=settings.proxy_server,
                    enable_screenshot=settings.enable_screenshot,
                ) as cdp_fb:
                    if has_pending_leads:
                        _comment_top_pending_lead(cdp_fb, db, settings, new_leads_count)
                    if dm_candidates:
                        _send_dm_candidates(cdp_fb, db, settings, dm_candidates)
                used_cdp = True
                gc.collect()
            except Exception as exc:
                logger.warning("Chromium CDP gặp lỗi (%s), chuyển sang Playwright...", exc)

        remaining_need_pw = has_publish or has_active_messenger or (not used_cdp and (has_pending_leads or bool(dm_candidates)))
        if remaining_need_pw:
            logger.info(
                "Cần Playwright (publish=%s, comment=%s, dm=%d, messenger=%s) -> dọn RAM và mở Chromium...",
                has_publish,
                (not used_cdp and has_pending_leads),
                (0 if used_cdp else len(dm_candidates)),
                has_active_messenger,
            )
            gc.collect()
            with FacebookBrowser(
                profile_dir=settings.browser_profile_dir,
                headless=settings.headless,
                proxy_server=settings.proxy_server,
                enable_screenshot=settings.enable_screenshot,
                screenshot_min_interval_sec=settings.screenshot_min_interval_sec,
            ) as fb:
                if not used_cdp and has_pending_leads:
                    _comment_top_pending_lead(fb, db, settings, new_leads_count)
                if has_publish:
                    process_publish_queue(fb, db)
                if not used_cdp and dm_candidates:
                    _send_dm_candidates(fb, db, settings, dm_candidates)
                if has_active_messenger:
                    _check_messenger_replies(fb, db, agent)

        export_commented_posts_report(db, settings.report_path)
        logger.info("Đã cập nhật báo cáo: %s", settings.report_path)
        gc.collect()
        logger.info("Đã hoàn tất chu kỳ và đóng trình duyệt để giải phóng tài nguyên.")
        return True

    # Fallback: Chạy toàn bộ bằng Playwright (khi dùng profile cục bộ chưa xuất cookie env hoặc cần tìm group theo từ khóa)
    with FacebookBrowser(
        profile_dir=settings.browser_profile_dir,
        headless=settings.headless,
        proxy_server=settings.proxy_server,
        enable_screenshot=settings.enable_screenshot,
        screenshot_min_interval_sec=settings.screenshot_min_interval_sec,
    ) as fb:
        if not fb.ensure_logged_in():
            logger.error("Chưa đăng nhập Facebook! Hãy chạy `python -m src.main --login` trước.")
            return False

        logger.info(
            "Đăng nhập hợp lệ. Theo dõi %d group cố định và %d từ khóa tìm kiếm...",
            len(settings.group_urls),
            len(settings.group_search_keywords),
        )

        # 0a. Xử lý hàng đợi tự động đăng bài (nếu có)
        process_publish_queue(fb, db)

        # 0b. Tổng hợp danh sách group: cố định (GROUP_URLS + link_group.txt) + tìm theo từ khóa (nếu không tắt)
        target_groups: list[str] = list(settings.group_urls)
        if settings.skip_group_search:
            logger.info(
                "Bỏ qua bước tìm kiếm group theo từ khóa (dùng trực tiếp %d group cố định).",
                len(target_groups),
            )
        else:
            for kw in settings.group_search_keywords:
                cached_groups = db.get_cached_keyword_groups(kw, max_age_hours=settings.group_cache_hours)
                if cached_groups is not None:
                    found = cached_groups[: settings.max_groups_per_keyword]
                    logger.info("Dùng cache %d group cho từ khóa '%s' (tối đa %.0fh).", len(found), kw, settings.group_cache_hours)
                else:
                    logger.info("Đang tìm group theo từ khóa: '%s'", kw)
                    found = fb.search_groups_by_keyword(kw, max_groups=settings.max_groups_per_keyword)
                    logger.info("Tìm thấy %d group cho từ khóa '%s'", len(found), kw)
                    if found:
                        db.set_cached_keyword_groups(kw, found)
                    human_sleep(3.0, 6.0)
                for g in found:
                    if g not in target_groups:
                        target_groups.append(g)

        # 1. Quét hết các group trong vòng này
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
            leads_in_g, dms_in_g = _analyze_and_save_posts(db, agent, group_url, posts)
            new_leads_count += leads_in_g
            if dms_in_g:
                _send_dm_candidates(fb, db, settings, dms_in_g)

        # 1b. Chọn 1 bài LEAD điểm cao nhất để comment
        _comment_top_pending_lead(fb, db, settings, new_leads_count)

        # 2. Kiểm tra tin nhắn phản hồi trên Messenger
        _check_messenger_replies(fb, db, agent)

        export_commented_posts_report(db, settings.report_path)
        logger.info("Đã cập nhật báo cáo: %s", settings.report_path)

    logger.info("Đã hoàn tất chu kỳ và đóng trình duyệt để giải phóng tài nguyên.")
    return True


def run_bot_loop() -> None:
    """Tự động chạy 1 chu kỳ mỗi 30 phút; giữ nguyên agent để bảo toàn cooldown API key/model."""
    cached_agent: GeminiLeadAgent | None = None
    cached_signature: tuple[tuple[str, ...], tuple[str, ...]] | None = None

    while True:
        settings = load_settings()
        sig = (tuple(settings.gemini_api_keys), tuple(settings.gemini_models))
        if settings.gemini_api_keys and (cached_agent is None or cached_signature != sig):
            cached_agent = GeminiLeadAgent(
                api_keys=settings.gemini_api_keys,
                models=settings.gemini_models,
                pricing_rules_path=settings.pricing_rules_path,
            )
            cached_signature = sig

        cycle_start = time.monotonic()
        try:
            ok = run_single_cycle(agent=cached_agent)
            if not ok:
                return
        except Exception as exc:
            logger.exception("Lỗi trong chu kỳ chạy bot: %s", exc)

        elapsed = int(time.monotonic() - cycle_start)
        wait_sec = max(60, settings.cycle_interval_sec - elapsed)
        logger.info(
            "Đã dừng trình duyệt sau chu kỳ (%d giây). Tự khởi động lại sau %d giây (~%d phút)...",
            elapsed,
            wait_sec,
            max(1, round(wait_sec / 60)),
        )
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
    parser.add_argument(
        "--once",
        action="store_true",
        help="Chạy đúng 1 chu kỳ (quét -> chọn 1 bài điểm cao nhất -> comment) rồi dừng hẳn.",
    )
    parser.add_argument(
        "--export-cookies",
        action="store_true",
        help="Xuất cookie Facebook từ profile cục bộ thành chuỗi FB_COOKIES_B64 để cấu hình trên Render.",
    )
    args = parser.parse_args()

    if args.login:
        run_login_mode()
    elif args.export_cookies:
        run_export_cookies_mode()
    elif args.publish_once:
        run_publish_once()
    elif args.once:
        run_single_cycle()
    else:
        run_bot_loop()


if __name__ == "__main__":
    main()
