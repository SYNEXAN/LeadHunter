"""Module AI sử dụng Gemini API để phân loại khách hàng, sinh bình luận và tư vấn báo giá."""

import logging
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
            "CHỈ True nếu người đăng ĐANG CÓ NHU CẦU TÌM NGƯỜI/ĐƠN VỊ lập trình/thiết kế trong phạm vi: "
            "Website, Web App, Mobile App, phần mềm/tool theo yêu cầu hoặc đồ án code web/app. "
            "False nếu ngoài phạm vi code web/app (chạy Ads, SEO thuần, thiết kế ảnh/logo, mua bán tài khoản, "
            "tuyển dụng nhân sự công ty), hoặc bài tự quảng cáo bán dịch vụ, chia sẻ kiến thức, spam."
        )
    )
    reason: str = Field(description="Lý do ngắn gọn vì sao chọn True hoặc False")
    comment_text: str = Field(
        description=(
            "Nội dung bình luận tự nhiên, ngắn gọn (1-2 câu) để tránh bộ lọc spam của Group Facebook. "
            "TUYỆT ĐỐI KHÔNG dùng các từ 'nhắn tin', 'inbox', 'liên hệ', 'nhận làm', 'báo giá'. "
            "Nếu nhắc trao đổi thì chỉ dùng từ viết tắt 'ib' (ví dụ: 'Check ib nha bác', 'Bác ib em trao đổi thêm nhé'), "
            "HOẶC tốt nhất là đặt 1 câu hỏi kỹ thuật/nghiệp vụ ngắn liên quan trực tiếp đến bài viết "
            "(ví dụ: 'Bác định làm hệ thống đặt lịch kết nối Zalo OA hay lưu trên web luôn vậy ạ?'). "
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


class ReplyPlan(BaseModel):
    """Kế hoạch trả lời tin nhắn khách hàng trên Messenger."""

    should_reply: bool = Field(
        description="True nếu cần trả lời khách hàng, False nếu cuộc hội thoại đã kết thúc tự nhiên."
    )
    reply_text: str = Field(
        description="Nội dung tin nhắn phản hồi tự nhiên, hỏi tiếp yêu cầu còn thiếu hoặc đưa báo giá."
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
        self._cooldown_until: dict[tuple[int, str], float] = {}
        self.pricing_rules_path = pricing_rules_path
        self.pricing_rules = self._load_pricing_rules(pricing_rules_path)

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

        for k_idx, m_name in candidates:
            client = self.clients[k_idx]
            try:
                return client.models.generate_content(
                    model=m_name,
                    contents=contents,
                    config=config,
                )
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
                    for m in self.models:
                        self._cooldown_until[(k_idx, m)] = time.time() + 3600
                    logger.warning("API key #%d không hợp lệ (%s), chuyển sang API key khác...", k_idx + 1, code)
                    continue
                if is_bad_model:
                    self._cooldown_until[(k_idx, m_name)] = time.time() + 86400
                    logger.warning("Model '%s' không khả dụng (404), chuyển sang model/API khác...", m_name)
                    continue
                if is_quota_or_busy:
                    # Hết token/RPD/RPM hoặc 503 -> nghỉ 15 phút rồi thử cặp tiếp theo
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
            "Hãy phân tích xem tác giả có phải khách hàng đang tìm người/đơn vị làm trong PHẠM VI CODE WEB / APP hay không.\n"
            "Phạm vi hợp lệ (is_lead=True): Thiết kế/lập trình Website, Web App, Mobile App, tool/phần mềm theo yêu cầu, "
            "nâng cấp/sửa lỗi web/app, hoặc thuê code đồ án web/app.\n"
            "Ngoài phạm vi hoặc không phải khách (is_lead=False): Chạy quảng cáo Ads, SEO/content thuần, thiết kế logo/banner/video, "
            "tuyển dụng nhân viên full-time, bài của developer/agency tự rao bán dịch vụ, hỏi bài tập lý thuyết không có nhu cầu thuê.\n"
            "Nếu đúng là khách hàng, hãy viết comment_text và dm_opening thật tự nhiên bằng tiếng Việt, "
            "không dùng ngôn từ quảng cáo lộ liễu hay spam. "
            "Riêng comment_text: tránh hoàn toàn các từ 'nhắn tin', 'inbox', 'liên hệ'; chỉ dùng viết tắt 'ib' "
            "hoặc hỏi 1 câu chuyên môn ngắn bám sát bài viết."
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
