"""Xuất báo cáo Word (.docx) tổng hợp các bài đăng Facebook đã comment theo mẫu chuẩn."""

from datetime import datetime
from pathlib import Path
import docx
from src.config import load_settings
from src.db import LeadDatabase


def _add_labeled_line(p: docx.text.paragraph.Paragraph, label: str, value: str) -> None:
    """Thêm dòng dạng 'Nhãn: giá trị' với phần nhãn in đậm."""
    run_label = p.add_run(label)
    run_label.bold = True
    p.add_run(value)


def export_commented_posts_report(db: LeadDatabase, output_path: Path) -> Path:
    """Tạo/cập nhật file báo cáo .docx từ danh sách bài đã comment trong leads.db."""
    posts = db.get_commented_posts()
    doc = docx.Document()

    doc.add_heading("Tổng hợp các bài đăng Facebook đã Comment", level=0)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    summary_p = doc.add_paragraph()
    summary_p.add_run(f"Thời gian xuất báo cáo: {now_str}\n")
    summary_p.add_run(f"Tổng số bài đã comment: {len(posts)} bài")

    doc.add_heading("1. Danh sách link bài đăng đã comment", level=1)
    for post in posts:
        doc.add_paragraph(post["post_url"], style="List Number")

    doc.add_heading("2. Chi tiết từng bài đăng", level=1)
    for idx, post in enumerate(posts, start=1):
        author_display = (post.get("author_name") or "").strip() or "(Không rõ tác giả)"
        doc.add_heading(f"Bài {idx}: {author_display}", level=2)

        detail_p = doc.add_paragraph()
        _add_labeled_line(detail_p, "Link bài viết: ", f"{post['post_url']}\n")
        _add_labeled_line(detail_p, "Group: ", f"{post['group_url']}\n")

        author_url = (post.get("author_profile_url") or "").strip()
        if author_url:
            _add_labeled_line(detail_p, "Trang cá nhân tác giả: ", f"{author_url}\n")

        post_time = (post.get("post_time") or "").strip() or "(Chưa ghi nhận)"
        _add_labeled_line(detail_p, "Thời gian bài viết đăng lên: ", f"{post_time}\n")
        _add_labeled_line(detail_p, "Thời gian bot quét (UTC): ", f"{post['created_at']}\n")

        _add_labeled_line(detail_p, "Nội dung bài viết:\n", f"{post['content']}\n")

        reason = (post.get("reason") or "").strip() or "(Không có)"
        _add_labeled_line(detail_p, "Lý do AI đánh giá là Lead:\n", f"{reason}\n")

        status = (post.get("comment_status") or "").strip() or "Đã gửi"
        comment_text = (post.get("comment_text") or "").strip() or "(Chưa lưu nội dung)"
        _add_labeled_line(detail_p, f"Nội dung đã comment ({status}):\n", comment_text)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output_path)
    return output_path


def main() -> None:
    """Chạy xuất báo cáo thủ công: `python -m src.report`."""
    settings = load_settings()
    db = LeadDatabase(settings.database_url)
    out = export_commented_posts_report(db, settings.report_path)
    print(f"Đã xuất báo cáo: {out}")


if __name__ == "__main__":
    main()
