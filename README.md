# Facebook Lead Bot (Playwright + Gemini AI + Docker)

Tool tự động quét các Group Facebook (ví dụ: nhóm Thiết kế Web), dùng Gemini AI để phân loại đúng khách hàng đang có nhu cầu, tự động bình luận, nhắn tin trực tiếp khai thác yêu cầu và báo giá theo bảng giá cấu hình sẵn.

## Cấu trúc dự án
- `src/main.py` — Vòng lặp chính chạy 24/7 và chế độ `--login`
- `src/fb_browser.py` — Điều khiển trình duyệt bằng Playwright (giữ cookie/profile)
- `src/ai_agent.py` — Gemini AI phân loại lead, viết comment và tư vấn báo giá
- `src/db.py` — SQLite lưu bài viết đã quét, giới hạn ngày và lịch sử hội thoại
- `pricing_rules.txt` — Bảng giá & quy tắc tư vấn (bạn tự chỉnh sửa không cần đụng code)
- `Dockerfile` & `docker-compose.yml` — Đóng gói chạy ngầm 24/7 trên VPS

## Hướng dẫn cài đặt & sử dụng

### Bước 1: Cấu hình môi trường
```bash
cp .env.example .env
# Mở file .env điền GEMINI_API_KEY và danh sách GROUP_URLS
```

Chỉnh sửa file `pricing_rules.txt` theo đúng bảng giá và dịch vụ của bạn.

### Bước 2: Đăng nhập Facebook lần đầu (trên máy có giao diện)
Do Facebook có xác thực 2FA/checkpoint, bạn cần đăng nhập 1 lần trên máy cá nhân để lưu phiên vào thư mục `data/browser_profile`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

python -m src.main --login
```
Đăng nhập xong trên cửa sổ Chromium, quay lại terminal nhấn **Enter** để lưu profile.

### Bước 3: Chạy ngầm 24/7 bằng Docker (trên VPS hoặc máy chủ)
Copy cả thư mục dự án (bao gồm thư mục `data/browser_profile` vừa đăng nhập) lên VPS, sau đó chạy:

```bash
docker compose up -d --build
docker compose logs -f
```

## Lưu ý an toàn tài khoản
- Không đặt `MAX_COMMENTS_PER_DAY` và `MAX_DMS_PER_DAY` quá cao (khuyên dùng `5 - 10` lượt/ngày với nick mới).
- Nếu chạy trên VPS có IP datacenter, nên gắn thêm Proxy dân cư (Residential Proxy) vào biến `PROXY_SERVER` trong `.env`.
- Kiểm tra định kỳ xem selector của Facebook có thay đổi không trong `src/fb_browser.py`.
