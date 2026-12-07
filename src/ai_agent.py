"""Module AI sử dụng Gemini API để phân loại khách hàng, sinh bình luận và tư vấn báo giá."""

import html
import logging
import textwrap
import threading
import time
from pathlib import Path
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field

logger = logging.getLogger("fb-lead-bot")


class LeadAnalysis(BaseModel):
    """Kết quả phân tích một bài viết trong Group Facebook."""

    is_lead: bool = Field(
        description=(
            "CHỈ True nếu người đăng ĐANG CÓ NHU CẦU TÌM NGƯỜI/ĐƠN VỊ thực hiện trong phạm vi: "
            "làm web (website, web app), làm app (mobile app, ứng dụng), làm báo cáo môn học (báo cáo đồ án/môn học CNTT), "
            "hoặc làm demo sản phẩm (MVP, demo đồ án/sản phẩm). "
            "False nếu ngoài phạm vi trên (chạy Ads, SEO thuần, thiết kế ảnh/logo/video, mua bán tài khoản, "
            "tuyển dụng nhân sự công ty), hoặc bài tự quảng cáo bán dịch vụ, chia sẻ kiến thức, spam."
        )
    )
    reason: str = Field(description="Lý do ngắn gọn vì sao chọn True hoặc False")
    complexity_score: int = Field(
        default=3,
        description=(
            "Đánh giá mức độ nhiều/ít yêu cầu của bài viết theo thang 1-5 để ưu tiên bài đơn giản nhất: "
            "1 = yêu cầu rất ít/đơn giản (web giới thiệu/landing page cơ bản, sửa lỗi nhỏ, báo cáo/đồ án nhỏ); "
            "2 = yêu cầu ít (web dịch vụ/bán hàng cơ bản, demo MVP gọn); "
            "3 = yêu cầu trung bình (web/app đặt lịch, quản lý chuẩn); "
            "4 = yêu cầu khá nhiều tính năng; "
            "5 = yêu cầu rất nhiều/phức tạp (ERP, XNK, nhiều phân quyền, tích hợp AI phức tạp). "
            "Đặt 5 nếu is_lead=False."
        ),
    )
    comment_text: str = Field(
        description=(
            "Nội dung bình luận tự nhiên, ngắn gọn (1-2 câu) để tránh bộ lọc spam của Group Facebook. "
            "TUYỆT ĐỐI KHÔNG dùng các từ 'nhắn tin', 'inbox', 'liên hệ', 'nhận làm', 'báo giá'; chỉ dùng viết tắt 'ib' khi kêu gọi trao đổi. "
            "Viết theo công thức: [Nhận định đúng bài toán / từng làm case tương tự] + [Gợi ý giá trị cụ thể: gửi demo, tư vấn luồng, check hướng xử lý, xem sườn mẫu] + [Kêu gọi ib nhẹ nhàng]. "
            "Linh hoạt xưng hô theo ngữ cảnh (mình - bạn với sinh viên/người trẻ; em - anh/chị hoặc em - bác với chủ doanh nghiệp/người đi làm) "
            "và nhắc đúng 1 từ khóa cụ thể trong bài đăng (vd: web bán nội thất, app chấm công, báo cáo hệ thống thư viện, demo AI chatbot). "
            "Để rỗng nếu is_lead=False."
        )
    )
    dm_opening: str = Field(
        description=(
            "Tin nhắn mở đầu gửi trực tiếp cho người đăng (2-3 câu), chào hỏi theo tên nếu có, "
            "bám sát nhu cầu trong bài viết và hỏi 1-2 câu đầu tiên để lấy yêu cầu. "
            "Để rỗng nếu is_lead=False."
        )
    )


class LeadAnalysisBatchItem(LeadAnalysis):
    """Kết quả phân tích 1 bài viết trong chế độ batch (kèm chỉ số bài)."""

    index: int = Field(description="Chỉ số (0-based) tương ứng với bài viết trong danh sách đầu vào.")


class LeadAnalysisBatch(BaseModel):
    """Danh sách kết quả phân tích nhiều bài viết trong 1 lần gọi Gemini."""

    items: list[LeadAnalysisBatchItem] = Field(
        description="Danh sách kết quả phân tích cho từng bài viết theo đúng index đầu vào."
    )


class ReplyPlan(BaseModel):
    """Kế hoạch trả lời tin nhắn khách hàng trên Messenger."""

    should_reply: bool = Field(
        description="True nếu cần trả lời khách hàng, False nếu cuộc hội thoại đã kết thúc tự nhiên."
    )
    reply_text: str = Field(
        description="Nội dung tin nhắn phản hồi tự nhiên, hỏi tiếp yêu cầu còn thiếu hoặc đưa báo giá."
    )


class GeneratedPost(BaseModel):
    """Nội dung bài viết và thông số ảnh minh họa do AI sinh cho chức năng tự động đăng bài."""

    post_content: str = Field(
        description=(
            "Nội dung bài viết Facebook tự nhiên, hấp dẫn bằng tiếng Việt, phù hợp chủ đề và mục đích, "
            "có mở đầu thu hút, 3-4 gạch đầu dòng giá trị rõ ràng, lời kêu gọi tương tác/nhắn tin tự nhiên và 2-4 hashtag liên quan."
        )
    )
    image_prompt: str = Field(
        description=(
            "Prompt tiếng Anh mô tả ảnh minh họa hiện đại, chuyên nghiệp, sạch sẽ (không chữ hoặc ít chữ) "
            "phù hợp để sinh ảnh đi kèm bài viết trên mạng xã hội."
        )
    )
    banner_badge: str = Field(
        description="Nhãn ngắn tiếng Việt (2-4 từ viết hoa) hiển thị trên góc ảnh banner, vd: 'GIẢI PHÁP CHUYÊN NGHIỆP'."
    )
    banner_headline: str = Field(
        description="Tiêu đề chính ngắn gọn, nổi bật bằng tiếng Việt (tối đa 8 từ) đặt trên ảnh minh họa."
    )
    banner_subheadline: str = Field(
        description="Dòng mô tả phụ súc tích bằng tiếng Việt (tối đa 14 từ) bên dưới tiêu đề."
    )
    banner_bullets: list[str] = Field(
        description="Đúng 3 điểm nổi bật ngắn gọn bằng tiếng Việt (mỗi ý 3-7 từ) hiển thị trên ảnh."
    )
    banner_cta: str = Field(
        description="Lời kêu gọi hành động ngắn trên nút của ảnh (3-6 từ), vd: 'Nhắn tin nhận demo ngay'."
    )
    accent_theme: str = Field(
        default="blue",
        description="Chọn 1 tông màu phù hợp nhất: 'blue', 'emerald', 'purple', hoặc 'amber'.",
    )


class GeminiLeadAgent:
    """Agent AI dùng Gemini để lọc lead và tư vấn báo giá, hỗ trợ xoay vòng nhiều API Key & Model."""

    def __init__(
        self,
        pricing_rules_path: Path,
        api_key: str = "",
        model: str = "gemini-2.5-flash",
        api_keys: list[str] | None = None,
        models: list[str] | None = None,
    ) -> None:
        keys = [k.strip() for k in (api_keys or []) if k.strip()]
        if api_key.strip() and api_key.strip() not in keys:
            keys.insert(0, api_key.strip())
        if not keys:
            raise ValueError("Cần ít nhất 1 Gemini API key.")

        model_list = [m.strip() for m in (models or []) if m.strip()]
        if not model_list:
            model_list = [model.strip() or "gemini-2.5-flash"]

        self.api_keys = keys
        self.models = model_list
        self.clients = [
            genai.Client(
                api_key=k,
                http_options=types.HttpOptions(api_version="v1beta"),
            )
            for k in self.api_keys
        ]
        # Lưu thời điểm hết cooldown cho từng cặp (key_idx, model_name)
        self._cooldown_lock = threading.Lock()
        self._cooldown_until: dict[tuple[int, str], float] = {}
        self._last_working: tuple[int, str] | None = None
        self._filter_available_models()
        self.pricing_rules_path = pricing_rules_path
        self.pricing_rules = self._load_pricing_rules(pricing_rules_path)

    def _filter_available_models(self) -> None:
        """Kiểm tra danh sách model khả dụng từ API key để loại bỏ các model đã ngừng hỗ trợ (404)."""
        try:
            supported: set[str] = set()
            for m in self.clients[0].models.list():
                name = (getattr(m, "name", "") or "").replace("models/", "").strip()
                actions = getattr(m, "supported_actions", None) or []
                if name and "generateContent" in actions:
                    supported.add(name)
            if supported:
                filtered = [m for m in self.models if m in supported]
                if filtered:
                    removed = [m for m in self.models if m not in supported]
                    if removed:
                        logger.info("Đã loại các model không còn khả dụng trên API key: %s", ", ".join(removed))
                    self.models = filtered
        except Exception as exc:
            logger.debug("Không thể tự lọc danh sách model từ API (%s), giữ nguyên cấu hình.", exc)

    def _get_pricing_rules(self) -> str:
        """Đọc lại file rule mỗi lần gọi để áp dụng thay đổi ngay lập tức."""
        self.pricing_rules = self._load_pricing_rules(self.pricing_rules_path)
        return self.pricing_rules

    def _generate_with_fallback(self, contents: str, config: types.GenerateContentConfig):
        """Gọi Gemini API và tự động chuyển API key / model khác khi hết token hoặc quá tải."""
        now = time.time()
        last_exc: Exception | None = None

        # Thử các cặp (key_idx, model) đang sẵn sàng (không trong cooldown)
        candidates: list[tuple[int, str]] = []
        with self._cooldown_lock:
            for k_idx in range(len(self.clients)):
                for m_name in self.models:
                    if self._cooldown_until.get((k_idx, m_name), 0) <= now:
                        candidates.append((k_idx, m_name))

            # Nếu tất cả đang cooldown, thử lại toàn bộ theo thứ tự từ đầu
            if not candidates:
                self._cooldown_until.clear()
                candidates = [
                    (k_idx, m_name)
                    for k_idx in range(len(self.clients))
                    for m_name in self.models
                ]

            # Ưu tiên gọi lại cặp (key_idx, model) vừa chạy thành công gần nhất
            if (
                self._last_working is not None
                and self._last_working in candidates
                and candidates[0] != self._last_working
            ):
                candidates.remove(self._last_working)
                candidates.insert(0, self._last_working)

        for k_idx, m_name in candidates:
            client = self.clients[k_idx]
            try:
                resp = client.models.generate_content(
                    model=m_name,
                    contents=contents,
                    config=config,
                )
                with self._cooldown_lock:
                    self._last_working = (k_idx, m_name)
                return resp
            except genai_errors.APIError as exc:
                last_exc = exc
                msg = str(exc).lower()
                code = getattr(exc, "code", None)
                is_quota_or_busy = (
                    code in (429, 503)
                    or "resource_exhausted" in msg
                    or "quota" in msg
                    or "rate limit" in msg
                    or "unavailable" in msg
                )
                is_bad_key = code in (401, 403) or "api key not valid" in msg
                is_bad_model = code == 404 or "not found" in msg

                if is_bad_key:
                    # Key hỏng/bị khóa -> cooldown toàn bộ model của key này 1 giờ
                    with self._cooldown_lock:
                        for m in self.models:
                            self._cooldown_until[(k_idx, m)] = time.time() + 3600
                    logger.warning("API key #%d không hợp lệ (%s), chuyển sang API key khác...", k_idx + 1, code)
                    continue
                if is_bad_model:
                    with self._cooldown_lock:
                        self._cooldown_until[(k_idx, m_name)] = time.time() + 86400
                    logger.warning("Model '%s' không khả dụng (404), chuyển sang model/API khác...", m_name)
                    continue
                if is_quota_or_busy:
                    # Hết token/RPD/RPM hoặc 503 -> nghỉ 15 phút rồi thử cặp tiếp theo
                    with self._cooldown_lock:
                        self._cooldown_until[(k_idx, m_name)] = time.time() + 900
                    logger.warning(
                        "API key #%d / model '%s' hết hạn mức hoặc quá tải (%s), tự động chuyển tiếp...",
                        k_idx + 1,
                        m_name,
                        code or "limit",
                    )
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Không còn API key hoặc model khả dụng.")

    @staticmethod
    def _load_pricing_rules(path: Path) -> str:
        if path.exists():
            return path.read_text(encoding="utf-8")
        return "Dịch vụ thiết kế website theo yêu cầu. Hãy hỏi rõ loại web, tính năng và ngân sách dự kiến."

    def analyze_post(self, author_name: str, post_content: str) -> LeadAnalysis:
        """Phân loại bài viết và sinh comment + tin nhắn mở đầu."""
        prompt = (
            f"Tác giả bài viết: {author_name or 'Bạn'}\n"
            f"Nội dung bài viết:\n\"\"\"\n{post_content}\n\"\"\"\n\n"
            "Hãy phân tích xem tác giả có phải khách hàng đang tìm người/đơn vị hỗ trợ trong ĐÚNG PHẠM VI sau hay không.\n"
            "Phạm vi hợp lệ (is_lead=True) CHỈ gồm các nhu cầu:\n"
            "1. Muốn làm web (Website, Web App, nâng cấp/sửa web).\n"
            "2. Muốn làm app (Mobile App, ứng dụng phần mềm).\n"
            "3. Làm báo cáo môn học (báo cáo đồ án, báo cáo thực tập/môn học CNTT).\n"
            "4. Làm demo sản phẩm (demo đồ án, prototype, MVP sản phẩm).\n"
            "Ngoài phạm vi hoặc không phải khách (is_lead=False): Chạy quảng cáo Ads, SEO/content thuần, thiết kế logo/banner/video, "
            "tuyển dụng nhân viên full-time, bài của developer/agency tự rao bán dịch vụ, hỏi đáp lý thuyết chung chung không có nhu cầu thuê/nhờ làm.\n"
            "Nếu đúng là khách hàng, hãy viết comment_text và dm_opening thật tự nhiên bằng tiếng Việt, "
            "không dùng ngôn từ quảng cáo lộ liễu hay spam.\n"
            "Riêng comment_text phải tuân thủ:\n"
            "- Chống spam: dài 1-2 câu tự nhiên; TUYỆT ĐỐI KHÔNG dùng các từ 'nhắn tin', 'inbox', 'liên hệ', 'nhận làm', 'báo giá'; chỉ dùng viết tắt 'ib'.\n"
            "- Công thức: [Nhận định đúng bài toán / từng làm case tương tự] + [Đưa 'mồi' giá trị cụ thể (gửi demo đã làm, tư vấn luồng, check nhanh hướng xử lý, xem sườn mẫu)] + [Kêu gọi ib nhẹ nhàng].\n"
            "- Mẹo tự nhiên: (1) Linh hoạt xưng hô theo ngữ cảnh (mình - bạn với sinh viên/người trẻ; em - anh/chị hoặc em - bác với chủ doanh nghiệp/người đi làm); "
            "(2) Nhắc đúng 1 từ khóa cụ thể từ bài đăng thay vì nói chung chung 'dự án của bạn' (vd: web bán nội thất, app chấm công, báo cáo hệ thống thư viện, demo AI chatbot); "
            "(3) Đưa lợi ích cụ thể trước khi kêu ib.\n"
            "- Tham khảo văn phong theo đúng nhóm nhu cầu:\n"
            "  + Website / Web App: nhấn mạnh có sẵn trang/demo tương tự hoặc bắt đúng điểm kỹ thuật (tối ưu tốc độ, phân quyền, thanh toán, backend/responsive/API) và rủ ib gửi demo hoặc check hướng xử lý.\n"
            "  + App (Mobile App / Phần mềm): nhấn mạnh từng làm luồng tương tự (Flutter/React Native tối ưu iOS & Android) hoặc gợi mở chốt phần còn thiếu để ước lượng tiến độ.\n"
            "  + Demo sản phẩm / MVP / Đồ án: nhấn mạnh có sẵn khung cơ bản dựng nhanh chạy thực tế để test/trình bày, hoặc lưu ý đoạn kỹ thuật sát sườn (xử lý dữ liệu, giao diện demo, deploy) rồi rủ ib gửi mẫu.\n"
            "  + Báo cáo môn học / Đồ án CNTT: nhấn mạnh từng hỗ trợ phân tích thiết kế, vẽ sơ đồ (ERD, Use Case) đúng chuẩn trường, hoặc có sẵn sườn trình bày & giải thích logic để bảo vệ, rủ ib gửi đề cương/xem cấu trúc mẫu."
        )

        response = self._generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Bạn là chuyên viên tư vấn thiết kế website. "
                    "Nhiệm vụ: lọc đúng khách hàng có nhu cầu thực và soạn lời chào tự nhiên như người thật.\n\n"
                    f"Thông tin dịch vụ & bảng giá:\n{self._get_pricing_rules()}"
                ),
                response_mime_type="application/json",
                response_schema=LeadAnalysis,
                temperature=0.4,
            ),
        )
        return response.parsed

    def analyze_posts_batch(
        self,
        posts: list[tuple[str, str]],
        batch_size: int = 6,
    ) -> list[LeadAnalysis]:
        """Phân loại nhiều bài viết theo từng lô để giảm số lần gọi Gemini API và tăng tốc độ."""
        if not posts:
            return []
        if len(posts) == 1:
            return [self.analyze_post(posts[0][0], posts[0][1])]

        results: list[LeadAnalysis | None] = [None] * len(posts)
        rules = self._get_pricing_rules()

        for start in range(0, len(posts), max(1, batch_size)):
            chunk = posts[start : start + max(1, batch_size)]
            if len(chunk) == 1:
                results[start] = self.analyze_post(chunk[0][0], chunk[0][1])
                continue

            blocks = []
            for local_idx, (author_name, post_content) in enumerate(chunk):
                blocks.append(
                    f"--- BÀI #{local_idx} ---\n"
                    f"Tác giả: {author_name or 'Bạn'}\n"
                    f"Nội dung:\n\"\"\"\n{(post_content or '')[:1500]}\n\"\"\""
                )

            prompt = (
                f"Dưới đây là {len(chunk)} bài viết từ Group Facebook (đánh số index từ 0 đến {len(chunk) - 1}).\n"
                "Hãy phân tích TỪNG bài và trả về đủ kết quả theo đúng index.\n\n"
                "Phạm vi hợp lệ (is_lead=True) CHỈ gồm các nhu cầu:\n"
                "1. Muốn làm web (Website, Web App, nâng cấp/sửa web).\n"
                "2. Muốn làm app (Mobile App, ứng dụng phần mềm).\n"
                "3. Làm báo cáo môn học (báo cáo đồ án, báo cáo thực tập/môn học CNTT).\n"
                "4. Làm demo sản phẩm (demo đồ án, prototype, MVP sản phẩm).\n"
                "Ngoài phạm vi hoặc không phải khách (is_lead=False): Ads, SEO thuần, thiết kế logo/banner/video, "
                "tuyển dụng full-time, developer/agency tự rao bán dịch vụ, hỏi đáp lý thuyết chung chung.\n"
                "Nếu is_lead=True: viết comment_text tự nhiên 1-2 câu (TUYỆT ĐỐI KHÔNG dùng 'nhắn tin', 'inbox', 'liên hệ', 'nhận làm', 'báo giá'; chỉ dùng 'ib'), "
                "nhắc đúng 1 từ khóa cụ thể từ bài đăng + gợi ý giá trị (gửi demo/tư vấn luồng/xem sườn mẫu) + rủ ib nhẹ nhàng; "
                "và viết dm_opening 2-3 câu tự nhiên.\n"
                "Nếu is_lead=False: đặt complexity_score=5, comment_text='', dm_opening=''.\n\n"
                + "\n\n".join(blocks)
            )

            try:
                response = self._generate_with_fallback(
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=(
                            "Bạn là chuyên viên tư vấn thiết kế website & phần mềm. "
                            "Nhiệm vụ: lọc đúng khách hàng có nhu cầu thực cho từng bài viết và soạn lời chào tự nhiên.\n\n"
                            f"Thông tin dịch vụ & bảng giá:\n{rules}"
                        ),
                        response_mime_type="application/json",
                        response_schema=LeadAnalysisBatch,
                        temperature=0.4,
                    ),
                )
                parsed_batch: LeadAnalysisBatch = response.parsed
                for item in (parsed_batch.items if parsed_batch else []):
                    if 0 <= item.index < len(chunk):
                        results[start + item.index] = LeadAnalysis(
                            is_lead=item.is_lead,
                            reason=item.reason,
                            complexity_score=item.complexity_score,
                            comment_text=item.comment_text,
                            dm_opening=item.dm_opening,
                        )
            except Exception as exc:
                logger.warning("Phân tích batch %d bài thất bại (%s), chuyển sang phân tích từng bài...", len(chunk), exc)

            # Fallback cho các bài chưa có kết quả trong lô
            for local_idx, (author_name, post_content) in enumerate(chunk):
                if results[start + local_idx] is None:
                    results[start + local_idx] = self.analyze_post(author_name, post_content)

        return [
            r
            if r is not None
            else LeadAnalysis(is_lead=False, reason="Không phân tích được", complexity_score=5, comment_text="", dm_opening="")
            for r in results
        ]

    def generate_messenger_reply(
        self, author_name: str, history: list[dict[str, str]], latest_user_msg: str
    ) -> ReplyPlan:
        """Sinh câu trả lời Messenger để lấy yêu cầu và báo giá dựa trên lịch sử chat."""
        history_text = "\n".join(
            f"{'Khách' if m['role'] == 'user' else 'Mình'}: {m['message']}"
            for m in history
        )
        prompt = (
            f"Khách hàng: {author_name or 'Bạn'}\n"
            f"Lịch sử trò chuyện gần đây:\n{history_text}\n\n"
            f"Tin nhắn mới nhất từ khách:\n\"\"\"\n{latest_user_msg}\n\"\"\"\n\n"
            "Hãy soạn câu trả lời tiếp theo để khai thác đủ yêu cầu (loại web, tính năng, ngân sách/thời gian) "
            "hoặc báo giá ước lượng nếu đã đủ thông tin."
        )

        response = self._generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Bạn là nhân viên tư vấn thiết kế web đang chat trực tiếp trên Messenger với khách hàng.\n"
                    "Tuân thủ chặt chẽ bảng giá và quy tắc tư vấn dưới đây:\n\n"
                    f"{self._get_pricing_rules()}"
                ),
                response_mime_type="application/json",
                response_schema=ReplyPlan,
                temperature=0.5,
            ),
        )
        return response.parsed

    def generate_publish_post(
        self,
        topic: str,
        purpose: str,
        keywords: list[str] | None = None,
    ) -> GeneratedPost:
        """Tự động sinh nội dung bài viết Facebook và thiết kế ảnh minh họa từ gợi ý chủ đề & mục đích."""
        kw_text = ", ".join(k.strip() for k in (keywords or []) if k.strip()) or "Chung / Trang cá nhân"
        prompt = (
            f"Chủ đề bài viết: {topic or 'Dịch vụ thiết kế web & giải pháp phần mềm'}\n"
            f"Mục đích bài viết: {purpose or 'Giới thiệu giải pháp, thu hút khách hàng nhắn tin tư vấn'}\n"
            f"Từ khóa nhóm Facebook mục tiêu: {kw_text}\n\n"
            "Hãy viết một bài đăng Facebook hoàn chỉnh bằng tiếng Việt thật tự nhiên, thu hút người đọc trong các hội nhóm trên:\n"
            "- Mở đầu bằng 1 câu hook đánh trúng vấn đề hoặc nhu cầu thực tế.\n"
            "- Trình bày 3-4 gạch đầu dòng giá trị/lợi ích rõ ràng, dễ đọc trên điện thoại.\n"
            "- Kêu gọi hành động tự nhiên, thân thiện (không sáo rỗng hay spam quá đà).\n"
            "- Kèm 2-4 hashtag phù hợp ở cuối bài.\n"
            "- Đồng thời tạo các trường thông tin ngắn gọn cho ảnh banner minh họa đi kèm."
        )

        response = self._generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Bạn là chuyên gia content marketing và thiết kế thông điệp trên Facebook tại Việt Nam.\n"
                    "Hãy dựa vào thông tin dịch vụ/quy tắc dưới đây (nếu liên quan) để viết bài sát thực tế:\n\n"
                    f"{self._get_pricing_rules()}"
                ),
                response_mime_type="application/json",
                response_schema=GeneratedPost,
                temperature=0.7,
            ),
        )
        return response.parsed

    def generate_post_image(self, generated: GeneratedPost, output_dir: Path) -> Path:
        """Sinh ảnh minh họa đi kèm bài viết (ưu tiên Gemini Image API có cooldown, fallback sang Pillow banner)."""
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / f"post_{int(time.time() * 1000)}.png"

        image_models = ["gemini-3.1-flash-lite-image", "gemini-3.1-flash-image"]
        now = time.time()
        for k_idx, client in enumerate(self.clients):
            for img_model in image_models:
                with self._cooldown_lock:
                    if self._cooldown_until.get((k_idx, img_model), 0) > now:
                        continue
                try:
                    resp = client.models.generate_content(
                        model=img_model,
                        contents=generated.image_prompt,
                        config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
                    )
                    candidates = getattr(resp, "candidates", None) or []
                    for cand in candidates:
                        parts = getattr(getattr(cand, "content", None), "parts", None) or []
                        for part in parts:
                            inline = getattr(part, "inline_data", None)
                            raw_data = getattr(inline, "data", None) if inline else None
                            if raw_data:
                                out_path.write_bytes(raw_data)
                                logger.info("Đã sinh ảnh bằng Gemini (%s): %s", img_model, out_path.name)
                                return out_path
                except Exception as exc:
                    msg = str(exc).lower()
                    ttl = 86400 if ("404" in msg or "not found" in msg) else 900
                    with self._cooldown_lock:
                        self._cooldown_until[(k_idx, img_model)] = time.time() + ttl
                    logger.debug("Không thể sinh ảnh bằng %s (%s), thử fallback...", img_model, exc)
                    continue

        self._render_banner_card(generated, out_path)
        logger.info("Đã tạo ảnh banner minh họa: %s", out_path.name)
        return out_path

    @staticmethod
    def _load_pil_font(size: int, bold: bool = False):
        """Nạp font hỗ trợ tiếng Việt có sẵn trên Linux/Docker cho Pillow."""
        from PIL import ImageFont

        candidates = (
            [
                "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            ]
            if bold
            else [
                "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            ]
        )
        for font_path in candidates:
            if Path(font_path).is_file():
                try:
                    return ImageFont.truetype(font_path, size=size)
                except Exception:
                    continue
        return ImageFont.load_default()

    @staticmethod
    def _render_banner_card(generated: GeneratedPost, out_path: Path) -> None:
        """Render ảnh banner 1200x900 siêu nhẹ bằng Pillow (không tốn RAM mở Chromium thứ 2)."""
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            GeminiLeadAgent._render_banner_card_playwright(generated, out_path)
            return

        palettes = {
            "blue": ((15, 23, 42), (30, 58, 138), (59, 130, 246), (96, 165, 250)),
            "emerald": ((6, 26, 21), (6, 95, 70), (16, 185, 129), (52, 211, 153)),
            "purple": ((22, 13, 41), (76, 29, 149), (139, 92, 246), (167, 139, 250)),
            "amber": ((31, 20, 7), (120, 53, 15), (245, 158, 11), (251, 191, 36)),
        }
        bg1, bg2, accent, accent_light = palettes.get(
            (generated.accent_theme or "blue").lower(), palettes["blue"]
        )

        width, height = 1200, 900
        img = Image.new("RGB", (width, height), bg1)
        draw = ImageDraw.Draw(img, "RGBA")

        # Nền gradient dọc nhẹ + lưới trang trí
        for y in range(0, height, 4):
            ratio = y / height
            r = int(bg2[0] * (1 - ratio) + bg1[0] * ratio)
            g = int(bg2[1] * (1 - ratio) + bg1[1] * ratio)
            b = int(bg2[2] * (1 - ratio) + bg1[2] * ratio)
            draw.rectangle([(0, y), (width, y + 4)], fill=(r, g, b))

        for x in range(0, width, 48):
            draw.line([(x, 0), (x, height)], fill=(255, 255, 255, 10), width=1)
        for y in range(0, height, 48):
            draw.line([(0, y), (width, y)], fill=(255, 255, 255, 10), width=1)

        # Card trung tâm
        draw.rounded_rectangle(
            [(56, 56), (width - 56, height - 56)],
            radius=32,
            fill=(15, 23, 42, 200),
            outline=(255, 255, 255, 40),
            width=2,
        )

        font_badge = GeminiLeadAgent._load_pil_font(20, bold=True)
        font_h1 = GeminiLeadAgent._load_pil_font(48, bold=True)
        font_sub = GeminiLeadAgent._load_pil_font(26, bold=False)
        font_bullet = GeminiLeadAgent._load_pil_font(25, bold=True)
        font_cta = GeminiLeadAgent._load_pil_font(25, bold=True)
        font_brand = GeminiLeadAgent._load_pil_font(21, bold=True)

        badge = (generated.banner_badge or "GIẢI PHÁP CÔNG NGHỆ").upper()[:36]
        headline = generated.banner_headline or "Giải pháp tối ưu cho nhu cầu của bạn"
        subheadline = generated.banner_subheadline or "Nhanh chóng • Chuyên nghiệp • Đúng tiến độ"
        cta = (generated.banner_cta or "Nhắn tin tư vấn ngay") + " ->"
        bullets = [b.strip() for b in (generated.banner_bullets or [])[:3] if b and b.strip()]
        if not bullets:
            bullets = [
                "Tư vấn giải pháp sát nhu cầu thực tế",
                "Triển khai nhanh, hỗ trợ tận tình",
                "Chi phí hợp lý, minh bạch rõ ràng",
            ]

        # Badge
        left_x = 120
        cur_y = 112
        badge_bbox = draw.textbbox((0, 0), badge, font=font_badge)
        bw = (badge_bbox[2] - badge_bbox[0]) + 44
        bh = (badge_bbox[3] - badge_bbox[1]) + 22
        draw.rounded_rectangle(
            [(left_x, cur_y), (left_x + bw, cur_y + bh)],
            radius=bh // 2,
            fill=(255, 255, 255, 22),
            outline=(*accent_light, 220),
            width=2,
        )
        draw.text((left_x + 22, cur_y + 9), badge, font=font_badge, fill=accent_light)
        cur_y += bh + 34

        # Headline (wrap tối đa 2 dòng)
        for line in textwrap.wrap(headline, width=32)[:2]:
            draw.text((left_x, cur_y), line, font=font_h1, fill=(255, 255, 255))
            cur_y += 62

        cur_y += 10
        # Subheadline (wrap tối đa 2 dòng)
        for line in textwrap.wrap(subheadline, width=58)[:2]:
            draw.text((left_x, cur_y), line, font=font_sub, fill=(203, 213, 225))
            cur_y += 38

        cur_y += 28
        # Bullets
        for b_text in bullets:
            box_h = 68
            draw.rounded_rectangle(
                [(left_x, cur_y), (width - left_x, cur_y + box_h)],
                radius=16,
                fill=(255, 255, 255, 16),
                outline=(255, 255, 255, 30),
                width=1,
            )
            draw.rounded_rectangle(
                [(left_x + 18, cur_y + 16), (left_x + 54, cur_y + 52)],
                radius=10,
                fill=accent,
            )
            draw.text((left_x + 28, cur_y + 19), "+", font=font_bullet, fill=(255, 255, 255))
            draw.text((left_x + 74, cur_y + 19), b_text[:62], font=font_bullet, fill=(241, 245, 249))
            cur_y += box_h + 18

        # Footer CTA + Brand
        footer_y = height - 178
        cta_bbox = draw.textbbox((0, 0), cta, font=font_cta)
        cw = (cta_bbox[2] - cta_bbox[0]) + 64
        ch = 64
        draw.rounded_rectangle(
            [(left_x, footer_y), (left_x + cw, footer_y + ch)],
            radius=16,
            fill=accent,
        )
        draw.text((left_x + 32, footer_y + 16), cta, font=font_cta, fill=(255, 255, 255))

        brand_text = "LeadHunter Studio"
        br_bbox = draw.textbbox((0, 0), brand_text, font=font_brand)
        br_w = br_bbox[2] - br_bbox[0]
        draw.text((width - left_x - br_w, footer_y + 20), brand_text, font=font_brand, fill=(148, 163, 184))

        img.save(out_path, format="PNG", optimize=True)

    @staticmethod
    def _render_banner_card_playwright(generated: GeneratedPost, out_path: Path) -> None:
        """Fallback render ảnh banner bằng Playwright Chromium nếu chưa cài Pillow."""
        from playwright.sync_api import sync_playwright

        palettes = {
            "blue": ("#0f172a", "#1e3a8a", "#3b82f6", "#60a5fa"),
            "emerald": ("#061a15", "#065f46", "#10b981", "#34d399"),
            "purple": ("#160d29", "#4c1d95", "#8b5cf6", "#a78bfa"),
            "amber": ("#1f1407", "#78350f", "#f59e0b", "#fbbf24"),
        }
        bg1, bg2, accent, accent_light = palettes.get(
            (generated.accent_theme or "blue").lower(), palettes["blue"]
        )

        badge = html.escape(generated.banner_badge or "GIẢI PHÁP CÔNG NGHỆ")
        headline = html.escape(generated.banner_headline or "Giải pháp tối ưu cho nhu cầu của bạn")
        subheadline = html.escape(generated.banner_subheadline or "Nhanh chóng • Chuyên nghiệp • Đúng tiến độ")
        cta = html.escape(generated.banner_cta or "Nhắn tin tư vấn ngay")
        bullets = [html.escape(b) for b in (generated.banner_bullets or [])[:3]]
        if not bullets:
            bullets = [
                "Tư vấn giải pháp sát nhu cầu thực tế",
                "Triển khai nhanh, hỗ trợ tận tình",
                "Chi phí hợp lý, minh bạch rõ ràng",
            ]

        bullets_html = "".join(
            f"""
            <div class="bullet">
              <div class="check">✓</div>
              <div class="bullet-text">{b}</div>
            </div>
            """
            for b in bullets
        )

        card_html = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: 1200px;
    height: 900px;
    font-family: "Noto Sans", "DejaVu Sans", "Liberation Sans", Arial, sans-serif;
    background: radial-gradient(circle at 85% 15%, {bg2} 0%, {bg1} 62%);
    color: #f8fafc;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 56px;
    position: relative;
    overflow: hidden;
  }}
  .grid-bg {{
    position: absolute;
    inset: 0;
    background-image:
      linear-gradient(rgba(255,255,255,0.035) 1px, transparent 1px),
      linear-gradient(90deg, rgba(255,255,255,0.035) 1px, transparent 1px);
    background-size: 48px 48px;
  }}
  .glow {{
    position: absolute;
    width: 520px;
    height: 520px;
    border-radius: 50%;
    background: {accent};
    opacity: 0.16;
    filter: blur(110px);
    right: -120px;
    top: -120px;
  }}
  .card {{
    position: relative;
    z-index: 2;
    width: 100%;
    height: 100%;
    background: rgba(15, 23, 42, 0.72);
    border: 1.5px solid rgba(255, 255, 255, 0.14);
    border-radius: 32px;
    padding: 56px 64px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    box-shadow: 0 30px 80px rgba(0, 0, 0, 0.45);
  }}
  .badge {{
    display: inline-block;
    align-self: flex-start;
    padding: 10px 20px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid {accent_light};
    color: {accent_light};
    font-size: 18px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }}
  .hero {{
    margin: 24px 0;
  }}
  h1 {{
    font-size: 54px;
    line-height: 1.2;
    font-weight: 800;
    color: #ffffff;
    margin-bottom: 18px;
  }}
  .sub {{
    font-size: 25px;
    line-height: 1.45;
    color: #cbd5e1;
  }}
  .bullets {{
    display: flex;
    flex-direction: column;
    gap: 16px;
    margin: 12px 0 28px;
  }}
  .bullet {{
    display: flex;
    align-items: center;
    gap: 18px;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid rgba(255, 255, 255, 0.1);
    border-radius: 16px;
    padding: 16px 22px;
  }}
  .check {{
    width: 36px;
    height: 36px;
    border-radius: 10px;
    background: {accent};
    color: #ffffff;
    font-size: 20px;
    font-weight: 800;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }}
  .bullet-text {{
    font-size: 24px;
    font-weight: 600;
    color: #f1f5f9;
  }}
  .footer {{
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  .cta {{
    display: inline-block;
    background: {accent};
    color: #ffffff;
    padding: 18px 34px;
    border-radius: 16px;
    font-size: 24px;
    font-weight: 700;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.35);
  }}
  .brand {{
    font-size: 20px;
    color: #94a3b8;
    font-weight: 600;
  }}
</style>
</head>
<body>
  <div class="grid-bg"></div>
  <div class="glow"></div>
  <div class="card">
    <div class="badge">{badge}</div>
    <div class="hero">
      <h1>{headline}</h1>
      <p class="sub">{subheadline}</p>
    </div>
    <div class="bullets">
      {bullets_html}
    </div>
    <div class="footer">
      <div class="cta">{cta} →</div>
      <div class="brand">LeadHunter Studio</div>
    </div>
  </div>
</body>
</html>"""

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
            try:
                page = browser.new_page(viewport={"width": 1200, "height": 900})
                page.set_content(card_html, wait_until="load")
                page.screenshot(path=str(out_path))
            finally:
                browser.close()
