"""Giao diện web quản lý Facebook Lead Bot: điều khiển tiến trình, xem log live và chỉnh rule/cài đặt."""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import date
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

from dotenv import dotenv_values
from src.ai_agent import GeminiLeadAgent
from src.config import load_settings
from src.db import LeadDatabase, get_database

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"
STATIC_LOGIN = Path(__file__).resolve().parent / "static" / "login.html"
LOG_FILE = PROJECT_ROOT / "data" / "bot.log"
SCREEN_FILE = PROJECT_ROOT / "data" / "playwright_screen.jpg"
GENERATED_IMAGES_DIR = PROJECT_ROOT / "data" / "generated_images"
ENV_FILE = PROJECT_ROOT / ".env"
SESSION_COOKIE_NAME = "leadhunter_session"
OAUTH_STATE_COOKIE_NAME = "leadhunter_oauth_state"

EDITABLE_ENV_KEYS = [
    "GEMINI_API_KEY",
    "GEMINI_API_KEYS",
    "GEMINI_MODEL",
    "GEMINI_MODELS",
    "GROUP_URLS",
    "GROUP_SEARCH_KEYWORDS",
    "MAX_GROUPS_PER_KEYWORD",
    "MAX_POST_AGE_DAYS",
    "MAX_COMMENTS_PER_DAY",
    "MAX_DMS_PER_DAY",
    "SCAN_INTERVAL_MIN_SEC",
    "SCAN_INTERVAL_MAX_SEC",
    "HEADLESS",
    "ENABLE_SCREENSHOT",
    "PROXY_SERVER",
]

_SESSION_CACHE_TTL = 60.0
_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE: dict[str, tuple[float, dict | None]] = {}


def _get_db() -> LeadDatabase:
    return get_database(_get_database_url())


def _invalidate_session_cache(token: str) -> None:
    if not token:
        return
    with _SESSION_CACHE_LOCK:
        _SESSION_CACHE.pop(token, None)


class BotProcessManager:
    """Quản lý vòng đời tiến trình chạy ngầm của `python -u -m src.main` và lưu log bền vững vào DB."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._started_at: float | None = None
        self._stopped_manually: bool = False
        self._db_hydrated: bool = False

    def _persist_db_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        try:
            _get_db().append_bot_logs(lines)
        except Exception:
            pass

    def _write_local_lines(self, lines: list[str]) -> None:
        if not lines:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._file_lock:
            try:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    for ln in lines:
                        f.write(ln + "\n")
            except OSError:
                pass

    def _emit_system_line(self, line: str) -> None:
        self._write_local_lines([line])
        try:
            print(line, flush=True)
        except Exception:
            pass
        self._persist_db_lines([line])

    def hydrate_logs_on_boot(self) -> None:
        """Khôi phục log cũ từ PostgreSQL nếu container vừa khởi động lại (ephemeral disk bị xóa)."""
        if self._db_hydrated:
            return
        self._db_hydrated = True
        has_local = self.log_path.exists() and self.log_path.stat().st_size > 0
        if has_local:
            return
        try:
            prev_lines = _get_db().get_recent_bot_logs(limit=400)
        except Exception:
            return
        if not prev_lines:
            return
        notice = (
            f"=== Server vừa khởi động lại lúc {time.strftime('%Y-%m-%d %H:%M:%S')} "
            "(nếu bot đang chạy trước đó bị tắt đột ngột, có thể Render đã restart do vượt RAM 512MB) ==="
        )
        prev_lines.append(notice)
        self._write_local_lines(prev_lines)
        self._persist_db_lines([notice])

    def _stream_process_output(self, proc: subprocess.Popen) -> None:
        """Đọc stdout/stderr của bot theo từng dòng -> ghi file, stdout container và lưu bền vững vào DB."""
        pending_db: list[str] = []
        last_flush = time.monotonic()

        def _flush_db() -> None:
            nonlocal last_flush
            if not pending_db:
                return
            batch = list(pending_db)
            pending_db.clear()
            last_flush = time.monotonic()
            self._persist_db_lines(batch)

        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    self._write_local_lines([line])
                    try:
                        print(f"[bot] {line}", flush=True)
                    except Exception:
                        pass
                    pending_db.append(line)
                    urgent = (
                        "[ERROR]" in line
                        or "[WARNING]" in line
                        or "mở Chromium" in line
                        or "Đã comment" in line
                        or "Đã gửi DM" in line
                        or "Hoàn tất" in line
                        or "Traceback" in line
                    )
                    if urgent or len(pending_db) >= 8 or (time.monotonic() - last_flush) >= 1.2:
                        _flush_db()
        except Exception:
            pass
        finally:
            _flush_db()
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            rc = proc.wait()
            with self._lock:
                manual = self._stopped_manually
                if self._proc is proc:
                    self._proc = None
                    self._started_at = None
                    self._stopped_manually = False

            if not manual:
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                if rc in (-9, 137):
                    msg = (
                        f"=== Tiến trình bot bị hệ thống tắt đột ngột lúc {now_str} "
                        f"(exit code {rc} — có thể vượt giới hạn RAM 512MB) ==="
                    )
                else:
                    msg = f"=== Tiến trình bot đã kết thúc lúc {now_str} (exit code {rc}) ==="
                self._emit_system_line(msg)

    def is_running(self) -> bool:
        with self._lock:
            return self._is_running_unlocked()

    def _is_running_unlocked(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None:
            return False
        return True

    def status(self) -> dict:
        with self._lock:
            return self.status_unlocked()

    def _start_cmd(self, extra_args: list[str] | None = None, banner: str = "Khởi chạy bot", ok_msg: str = "Đã khởi chạy bot.") -> dict:
        with self._lock:
            if self._is_running_unlocked():
                return {"ok": False, "message": "Bot đang chạy rồi.", "status": self.status_unlocked()}

            self._stopped_manually = False
            self._emit_system_line(f"=== {banner} lúc {time.strftime('%Y-%m-%d %H:%M:%S')} ===")

            cmd = [sys.executable, "-u", "-m", "src.main", *(extra_args or [])]
            proc = subprocess.Popen(
                cmd,
                cwd=str(PROJECT_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            self._proc = proc
            self._started_at = time.time()
            threading.Thread(
                target=self._stream_process_output,
                args=(proc,),
                name="bot-log-streamer",
                daemon=True,
            ).start()
            return {"ok": True, "message": ok_msg, "status": self.status_unlocked()}

    def start(self) -> dict:
        return self._start_cmd()

    def start_publish_once(self) -> dict:
        return self._start_cmd(
            extra_args=["--publish-once"],
            banner="Chạy 1 lượt tự động đăng bài",
            ok_msg="Đã khởi chạy lượt tự động đăng bài! Theo dõi tiến trình tại tab Log.",
        )

    def status_unlocked(self) -> dict:
        running = self._is_running_unlocked()
        return {
            "running": running,
            "pid": self._proc.pid if running and self._proc else None,
            "uptime_sec": int(time.time() - self._started_at) if running and self._started_at else 0,
        }

    def stop(self) -> dict:
        with self._lock:
            if not self._is_running_unlocked() or self._proc is None:
                return {"ok": False, "message": "Bot hiện không chạy.", "status": self.status_unlocked()}

            self._stopped_manually = True
            proc = self._proc
            pid = proc.pid
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                proc.wait(timeout=3)
            except ProcessLookupError:
                pass

            self._proc = None
            self._started_at = None

        self._emit_system_line(f"=== Đã dừng bot lúc {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
        return {"ok": True, "message": "Đã dừng bot.", "status": self.status()}

    def read_logs(self, tail: int = 250) -> list[str]:
        self.hydrate_logs_on_boot()
        if self.log_path.exists():
            with self._file_lock:
                with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                    lines = [line.rstrip("\r\n") for line in deque(f, maxlen=tail)]
            if lines:
                return lines
        try:
            return _get_db().get_recent_bot_logs(limit=tail)
        except Exception:
            return []

    def clear_logs(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._file_lock:
            with open(self.log_path, "w", encoding="utf-8") as f:
                f.write("")
        try:
            _get_db().clear_bot_logs()
        except Exception:
            pass


BOT_MANAGER = BotProcessManager(LOG_FILE)


def _get_pricing_rules_path() -> Path:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    raw_path = (env_vals.get("PRICING_RULES_PATH") or "./pricing_rules.txt").strip()
    path = Path(raw_path)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def _env_str(key: str, default: str = "") -> str:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    val = os.getenv(key)
    if val is None:
        val = env_vals.get(key)
    return str(val if val is not None else default).strip()


def _get_database_url() -> str:
    return _env_str("DATABASE_URL", "postgresql://postgres@127.0.0.1:5432/fb_lead_bot")


def _is_auth_required() -> bool:
    return _env_str("AUTH_REQUIRED", "true").lower() not in ("0", "false", "no")


def _get_allowed_emails() -> set[str]:
    raw = _env_str("ALLOWED_EMAILS", "")
    return {
        e.strip().lower()
        for e in raw.replace("\n", ",").split(",")
        if e.strip()
    }


def _is_email_allowed(email: str) -> bool:
    allowed = _get_allowed_emails()
    if not allowed:
        return True
    return email.strip().lower() in allowed


def _google_oauth_config() -> tuple[str, str]:
    return _env_str("GOOGLE_CLIENT_ID", ""), _env_str("GOOGLE_CLIENT_SECRET", "")


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256$200000${salt}${dk.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    try:
        algo, iters_str, salt, expected_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            int(iters_str),
        )
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def _exchange_google_code(
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> dict:
    token_data = urlencode({
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode("utf-8")
    token_req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=token_data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(token_req, timeout=15) as resp:
        token_json = json.loads(resp.read().decode("utf-8"))

    access_token = token_json.get("access_token")
    if not access_token:
        raise RuntimeError("Không lấy được access_token từ Google.")

    userinfo_req = urllib.request.Request(
        "https://www.googleapis.com/oauth2/v3/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    with urllib.request.urlopen(userinfo_req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


def _read_settings() -> dict:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    result: dict[str, str] = {}
    for key in EDITABLE_ENV_KEYS:
        val = (env_vals.get(key) or "").strip()
        if key == "GEMINI_API_KEY":
            result[key] = _mask_secret(val)
            result["GEMINI_API_KEY_SET"] = "true" if val else "false"
        elif key == "GEMINI_API_KEYS":
            keys = [k.strip() for k in val.replace("\n", ",").split(",") if k.strip()]
            result[key] = ", ".join(_mask_secret(k) for k in keys)
            result["GEMINI_API_KEYS_COUNT"] = str(len(keys))
        else:
            result[key] = val
    return result


def _write_settings(updates: dict[str, str]) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    cleaned_updates: dict[str, str] = {}
    for key in EDITABLE_ENV_KEYS:
        if key not in updates:
            continue
        val = str(updates[key]).strip()
        if key in ("GEMINI_API_KEY", "GEMINI_API_KEYS") and (not val or "*" in val):
            continue
        if key in ("GEMINI_API_KEYS", "GEMINI_MODELS"):
            val = ",".join(item.strip() for item in val.replace("\n", ",").split(",") if item.strip())
        cleaned_updates[key] = val.replace("\n", " ").replace("\r", "")

    seen_keys: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        k = line.split("=", 1)[0].strip()
        if k in cleaned_updates:
            new_lines.append(f"{k}={cleaned_updates[k]}")
            seen_keys.add(k)
        else:
            new_lines.append(line)

    for k, v in cleaned_updates.items():
        if k not in seen_keys:
            new_lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _read_leads_summary() -> dict:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    max_comments = int((env_vals.get("MAX_COMMENTS_PER_DAY") or "10").strip() or 10)
    max_dms = int((env_vals.get("MAX_DMS_PER_DAY") or "8").strip() or 8)

    try:
        db = _get_db()
        return db.get_leads_summary(max_comments=max_comments, max_dms=max_dms)
    except Exception:
        return {
            "today_comments": 0,
            "today_dms": 0,
            "max_comments_per_day": max_comments,
            "max_dms_per_day": max_dms,
            "total_posts": 0,
            "total_leads": 0,
            "recent_leads": [],
        }


class BotRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler phục vụ giao diện web và REST API nội bộ."""

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(
        self,
        payload: dict | list,
        status: int = HTTPStatus.OK,
        cookies: list[str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for cookie_val in cookies or []:
            self.send_header("Set-Cookie", cookie_val)
        self.end_headers()
        self.wfile.write(body)

    def _send_redirect(self, location: str, cookies: list[str] | None = None) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        for cookie_val in cookies or []:
            self.send_header("Set-Cookie", cookie_val)
        self.end_headers()

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _get_base_url(self) -> str:
        proto = "https" if self._is_https() else "http"
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost:8080").split(",")[0].strip()
        return f"{proto}://{host}"

    def _get_google_redirect_uri(self) -> str:
        custom = _env_str("GOOGLE_REDIRECT_URI", "")
        if custom:
            return custom
        return f"{self._get_base_url()}/auth/google/callback"

    def _get_cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return ""
        morsel = c.get(name)
        return morsel.value if morsel else ""

    def _make_cookie(self, name: str, value: str, max_age: int) -> str:
        parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _get_current_user(self) -> dict | None:
        token = self._get_cookie(SESSION_COOKIE_NAME)
        if not token:
            return None
        now = time.monotonic()
        with _SESSION_CACHE_LOCK:
            cached = _SESSION_CACHE.get(token)
            if cached is not None and cached[0] > now:
                user = cached[1]
                if not user or not _is_email_allowed(user.get("email", "")):
                    return None
                return user
        try:
            db = _get_db()
            user = db.get_session_user(token)
        except Exception:
            return None
        with _SESSION_CACHE_LOCK:
            if len(_SESSION_CACHE) > 256:
                _SESSION_CACHE.clear()
            _SESSION_CACHE[token] = (now + _SESSION_CACHE_TTL, user)
        if not user:
            return None
        if not _is_email_allowed(user.get("email", "")):
            return None
        return user

    def _require_auth_api(self) -> bool:
        if not _is_auth_required():
            return True
        if self._get_current_user() is None:
            self._send_json(
                {"ok": False, "error": "unauthorized", "message": "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại."},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return False
        return True

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            self._send_json({"ok": True})
            return

        if path == "/api/auth/me":
            user = self._get_current_user()
            client_id, client_secret = _google_oauth_config()
            self._send_json({
                "ok": True,
                "authenticated": (user is not None) or (not _is_auth_required()),
                "auth_required": _is_auth_required(),
                "google_enabled": bool(client_id and client_secret),
                "allowed_emails_configured": bool(_get_allowed_emails()),
                "user": user,
            })
            return

        if path == "/login":
            if (not _is_auth_required()) or (self._get_current_user() is not None):
                self._send_redirect("/")
                return
            if not STATIC_LOGIN.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "Missing login.html")
                return
            html = STATIC_LOGIN.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/auth/google":
            client_id, client_secret = _google_oauth_config()
            if not client_id or not client_secret:
                msg = quote("Chưa cấu hình GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET trên server.")
                self._send_redirect(f"/login?error={msg}")
                return
            state = secrets.token_urlsafe(24)
            params = urlencode({
                "client_id": client_id,
                "redirect_uri": self._get_google_redirect_uri(),
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "prompt": "select_account",
            })
            state_cookie = self._make_cookie(OAUTH_STATE_COOKIE_NAME, state, max_age=600)
            self._send_redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{params}", cookies=[state_cookie])
            return

        if path == "/auth/google/callback":
            qs = parse_qs(parsed.query)
            err = (qs.get("error") or [""])[0].strip()
            if err:
                msg = quote(f"Đăng nhập Google bị hủy hoặc lỗi: {err}")
                self._send_redirect(f"/login?error={msg}")
                return
            code = (qs.get("code") or [""])[0].strip()
            state = (qs.get("state") or [""])[0].strip()
            expected_state = self._get_cookie(OAUTH_STATE_COOKIE_NAME)
            clear_state = self._make_cookie(OAUTH_STATE_COOKIE_NAME, "", max_age=0)
            if not code or not state or not expected_state or not hmac.compare_digest(state, expected_state):
                msg = quote("Phiên xác thực Google không hợp lệ hoặc đã hết hạn. Vui lòng thử lại.")
                self._send_redirect(f"/login?error={msg}", cookies=[clear_state])
                return

            client_id, client_secret = _google_oauth_config()
            try:
                userinfo = _exchange_google_code(
                    code=code,
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uri=self._get_google_redirect_uri(),
                )
            except Exception as exc:
                msg = quote(f"Lỗi xác thực với Google: {exc}")
                self._send_redirect(f"/login?error={msg}", cookies=[clear_state])
                return

            email = str(userinfo.get("email") or "").strip().lower()
            email_verified = bool(userinfo.get("email_verified", False))
            if not email or not email_verified:
                msg = quote("Tài khoản Google chưa xác minh email.")
                self._send_redirect(f"/login?error={msg}", cookies=[clear_state])
                return
            if not _is_email_allowed(email):
                msg = quote(f"Email {email} chưa nằm trong danh sách ALLOWED_EMAILS được phép truy cập.")
                self._send_redirect(f"/login?error={msg}", cookies=[clear_state])
                return

            db = _get_db()
            user = db.upsert_google_user(
                email=email,
                name=str(userinfo.get("name") or ""),
                avatar_url=str(userinfo.get("picture") or ""),
                google_sub=str(userinfo.get("sub") or ""),
            )
            session_token = secrets.token_urlsafe(32)
            db.create_session(user_id=int(user["id"]), token=session_token, ttl_days=7)
            session_cookie = self._make_cookie(SESSION_COOKIE_NAME, session_token, max_age=7 * 86400)
            self._send_redirect("/", cookies=[clear_state, session_cookie])
            return

        if path == "/" or path == "/index.html":
            if _is_auth_required() and self._get_current_user() is None:
                self._send_redirect("/login")
                return
            if not STATIC_INDEX.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "Missing index.html")
                return
            html = STATIC_INDEX.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if path.startswith("/api/") and not self._require_auth_api():
            return

        if path == "/api/bot/status":
            self._send_json(BOT_MANAGER.status())
            return

        if path == "/api/logs":
            qs = parse_qs(parsed.query)
            tail = min(max(int(qs.get("tail", ["250"])[0]), 10), 2000)
            self._send_json({"lines": BOT_MANAGER.read_logs(tail=tail)})
            return

        if path == "/api/rules":
            rules_path = _get_pricing_rules_path()
            content = rules_path.read_text(encoding="utf-8") if rules_path.exists() else ""
            self._send_json({"path": str(rules_path), "content": content})
            return

        if path == "/api/settings":
            self._send_json({"path": str(ENV_FILE), "settings": _read_settings()})
            return

        if path == "/api/leads":
            self._send_json(_read_leads_summary())
            return

        if path == "/api/publish":
            db = _get_db()
            env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
            configured_groups = [
                g.strip() for g in str(env_vals.get("GROUP_URLS") or "").split(",") if g.strip()
            ]
            known_groups = list(dict.fromkeys(configured_groups + db.get_known_group_urls(limit=50)))
            self._send_json({
                "tasks": db.get_publish_tasks(limit=50),
                "campaigns": db.get_publish_campaigns(limit=50),
                "known_groups": known_groups,
                "bot_running": BOT_MANAGER.is_running(),
            })
            return

        if path == "/api/publish/campaigns":
            db = _get_db()
            self._send_json({"ok": True, "campaigns": db.get_publish_campaigns(limit=50)})
            return

        if path == "/api/generated-image":
            qs = parse_qs(parsed.query)
            raw_name = (qs.get("name") or [""])[0].strip()
            safe_name = Path(raw_name).name
            if not safe_name:
                self._send_json({"ok": False, "message": "Thiếu tên ảnh"}, status=HTTPStatus.BAD_REQUEST)
                return
            img_path = (GENERATED_IMAGES_DIR / safe_name).resolve()
            if img_path.parent != GENERATED_IMAGES_DIR.resolve() or not img_path.exists():
                self._send_json({"ok": False, "message": "Không tìm thấy ảnh"}, status=HTTPStatus.NOT_FOUND)
                return
            try:
                data = img_path.read_bytes()
                ctype = "image/jpeg" if img_path.suffix.lower() in (".jpg", ".jpeg") else "image/png"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                self._send_json({"ok": False}, status=HTTPStatus.NOT_FOUND)
            return

        if path == "/api/screen":
            if not SCREEN_FILE.exists():
                self._send_json({"ok": False, "message": "Chưa có ảnh màn hình"}, status=HTTPStatus.NOT_FOUND)
                return
            try:
                data = SCREEN_FILE.read_bytes()
                mtime = time.strftime("%H:%M:%S", time.localtime(SCREEN_FILE.stat().st_mtime))
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Screen-Time", mtime)
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                self._send_json({"ok": False}, status=HTTPStatus.NOT_FOUND)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        path = urlparse(self.path).path

        try:
            if path == "/api/auth/register":
                data = self._read_json_body()
                email = str(data.get("email") or "").strip().lower()
                name = str(data.get("name") or "").strip()
                password = str(data.get("password") or "")
                if not email or "@" not in email:
                    self._send_json({"ok": False, "message": "Email không hợp lệ."}, status=HTTPStatus.BAD_REQUEST)
                    return
                if len(password) < 6:
                    self._send_json({"ok": False, "message": "Mật khẩu cần ít nhất 6 ký tự."}, status=HTTPStatus.BAD_REQUEST)
                    return
                if not _is_email_allowed(email):
                    self._send_json(
                        {"ok": False, "message": f"Email {email} không nằm trong danh sách ALLOWED_EMAILS được phép đăng ký."},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return
                db = _get_db()
                if db.get_user_by_email(email) is not None:
                    self._send_json({"ok": False, "message": "Email này đã được đăng ký. Hãy chuyển sang đăng nhập."}, status=HTTPStatus.CONFLICT)
                    return
                user = db.create_local_user(email=email, name=name, password_hash=_hash_password(password))
                token = secrets.token_urlsafe(32)
                db.create_session(user_id=int(user["id"]), token=token, ttl_days=7)
                cookie = self._make_cookie(SESSION_COOKIE_NAME, token, max_age=7 * 86400)
                self._send_json({"ok": True, "user": user}, cookies=[cookie])
                return

            if path == "/api/auth/login":
                data = self._read_json_body()
                email = str(data.get("email") or "").strip().lower()
                password = str(data.get("password") or "")
                if not email or not password:
                    self._send_json({"ok": False, "message": "Vui lòng nhập đầy đủ email và mật khẩu."}, status=HTTPStatus.BAD_REQUEST)
                    return
                if not _is_email_allowed(email):
                    self._send_json(
                        {"ok": False, "message": f"Email {email} không nằm trong danh sách ALLOWED_EMAILS được phép truy cập."},
                        status=HTTPStatus.FORBIDDEN,
                    )
                    return
                db = _get_db()
                user = db.get_user_by_email(email)
                if not user or not user.get("password_hash") or not _verify_password(password, user["password_hash"]):
                    self._send_json({"ok": False, "message": "Email hoặc mật khẩu không đúng (hoặc tài khoản này chỉ đăng nhập bằng Google)."}, status=HTTPStatus.UNAUTHORIZED)
                    return
                token = secrets.token_urlsafe(32)
                db.create_session(user_id=int(user["id"]), token=token, ttl_days=7)
                cookie = self._make_cookie(SESSION_COOKIE_NAME, token, max_age=7 * 86400)
                safe_user = {k: user[k] for k in ("id", "email", "name", "avatar_url", "provider")}
                self._send_json({"ok": True, "user": safe_user}, cookies=[cookie])
                return

            if path == "/api/auth/logout":
                token = self._get_cookie(SESSION_COOKIE_NAME)
                if token:
                    _invalidate_session_cache(token)
                    try:
                        _get_db().delete_session(token)
                    except Exception:
                        pass
                clear_cookie = self._make_cookie(SESSION_COOKIE_NAME, "", max_age=0)
                self._send_json({"ok": True}, cookies=[clear_cookie])
                return

            if path.startswith("/api/") and not self._require_auth_api():
                return

            if path == "/api/bot/start":
                self._send_json(BOT_MANAGER.start())
                return

            if path == "/api/bot/stop":
                self._send_json(BOT_MANAGER.stop())
                return

            if path == "/api/logs/clear":
                BOT_MANAGER.clear_logs()
                self._send_json({"ok": True})
                return

            if path == "/api/rules":
                data = self._read_json_body()
                content = str(data.get("content", ""))
                rules_path = _get_pricing_rules_path()
                rules_path.parent.mkdir(parents=True, exist_ok=True)
                rules_path.write_text(content, encoding="utf-8")
                self._send_json({"ok": True, "message": "Đã lưu file pricing_rules.txt!"})
                return

            if path == "/api/settings":
                data = self._read_json_body()
                settings = data.get("settings")
                if not isinstance(settings, dict):
                    self._send_json({"ok": False, "message": "Dữ liệu không hợp lệ."}, status=HTTPStatus.BAD_REQUEST)
                    return
                _write_settings(settings)
                self._send_json({"ok": True, "message": "Đã lưu cấu hình .env! (Khởi động lại bot nếu đang chạy để áp dụng cài đặt mới)"})
                return

            if path == "/api/publish/generate":
                data = self._read_json_body()
                topic = str(data.get("topic", "")).strip()
                purpose = str(data.get("purpose", "")).strip()
                raw_kw = data.get("group_keywords") or []
                keywords = (
                    [str(k).strip() for k in raw_kw if str(k).strip()]
                    if isinstance(raw_kw, list)
                    else [k.strip() for k in str(raw_kw).replace("\n", ",").split(",") if k.strip()]
                )
                generate_image = bool(data.get("generate_image", True))

                if not topic and not purpose:
                    self._send_json(
                        {"ok": False, "message": "Vui lòng nhập ít nhất Chủ đề hoặc Mục đích bài viết."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                settings = load_settings()
                if not settings.gemini_api_keys:
                    self._send_json(
                        {"ok": False, "message": "Thiếu GEMINI_API_KEY trong phần Cài đặt (.env)."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                agent = GeminiLeadAgent(
                    api_keys=settings.gemini_api_keys,
                    models=settings.gemini_models,
                    pricing_rules_path=_get_pricing_rules_path(),
                )
                generated = agent.generate_publish_post(topic=topic, purpose=purpose, keywords=keywords)
                img_path_str = ""
                img_url = ""
                if generate_image:
                    img_path = agent.generate_post_image(generated, GENERATED_IMAGES_DIR)
                    img_path_str = str(img_path)
                    img_url = f"/api/generated-image?name={img_path.name}"

                self._send_json({
                    "ok": True,
                    "message": "AI đã tạo xong nội dung bài viết" + (" và ảnh minh họa!" if img_path_str else "!"),
                    "content": generated.post_content,
                    "image_path": img_path_str,
                    "image_url": img_url,
                })
                return

            if path == "/api/publish":
                data = self._read_json_body()
                content = str(data.get("content", "")).strip()
                topic = str(data.get("topic", "")).strip()
                purpose = str(data.get("purpose", "")).strip()
                post_to_profile = bool(data.get("post_to_profile", False))
                auto_generate_image = bool(data.get("auto_generate_image", True))
                max_groups_per_keyword = max(1, min(25, int(data.get("max_groups_per_keyword") or 5)))

                raw_kw = data.get("group_keywords") or []
                group_keywords = (
                    [str(k).strip() for k in raw_kw if str(k).strip()]
                    if isinstance(raw_kw, list)
                    else [k.strip() for k in str(raw_kw).replace("\n", ",").split(",") if k.strip()]
                )

                raw_groups = data.get("group_urls") or []
                group_urls = [str(u).strip() for u in raw_groups if str(u).strip()]
                raw_images = data.get("image_paths") or []
                image_paths = [str(p).strip() for p in raw_images if str(p).strip()]
                run_now = bool(data.get("run_now", False))

                if not post_to_profile and not group_keywords and not group_urls:
                    self._send_json(
                        {"ok": False, "message": "Hãy nhập Từ khóa tìm Group hoặc chọn Trang cá nhân / URL Group."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                generated_img_url = ""
                if not content:
                    if not topic and not purpose:
                        self._send_json(
                            {"ok": False, "message": "Vui lòng nhập Chủ đề / Mục đích bài viết (hoặc nhập sẵn nội dung)."},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    settings = load_settings()
                    if not settings.gemini_api_keys:
                        self._send_json(
                            {"ok": False, "message": "Thiếu GEMINI_API_KEY trong phần Cài đặt (.env) để AI tự viết bài."},
                            status=HTTPStatus.BAD_REQUEST,
                        )
                        return
                    agent = GeminiLeadAgent(
                        api_keys=settings.gemini_api_keys,
                        models=settings.gemini_models,
                        pricing_rules_path=_get_pricing_rules_path(),
                    )
                    generated = agent.generate_publish_post(
                        topic=topic,
                        purpose=purpose,
                        keywords=group_keywords,
                    )
                    content = generated.post_content
                    if auto_generate_image and not image_paths:
                        img_path = agent.generate_post_image(generated, GENERATED_IMAGES_DIR)
                        image_paths = [str(img_path)]
                        generated_img_url = f"/api/generated-image?name={img_path.name}"

                db = _get_db()
                created_ids: list[int] = []
                if post_to_profile:
                    created_ids.append(
                        db.enqueue_publish_task("profile", "https://www.facebook.com/me", content, image_paths)
                    )
                for kw in dict.fromkeys(group_keywords):
                    created_ids.append(
                        db.enqueue_publish_task(
                            "keyword",
                            kw,
                            content,
                            image_paths,
                            max_groups=max_groups_per_keyword,
                        )
                    )
                for g_url in dict.fromkeys(group_urls):
                    created_ids.append(db.enqueue_publish_task("group", g_url, content, image_paths))

                if run_now:
                    if BOT_MANAGER.is_running():
                        self._send_json({
                            "ok": True,
                            "message": f"Đã thêm {len(created_ids)} tác vụ vào hàng đợi. Bot đang chạy sẽ tự động tìm group & đăng bài!",
                            "content": content,
                            "image_paths": image_paths,
                            "image_url": generated_img_url,
                        })
                    else:
                        res = BOT_MANAGER.start_publish_once()
                        self._send_json({
                            "ok": res.get("ok", True),
                            "message": f"Đã thêm {len(created_ids)} tác vụ và khởi chạy lượt tìm group & đăng ngay!",
                            "content": content,
                            "image_paths": image_paths,
                            "image_url": generated_img_url,
                        })
                else:
                    self._send_json({
                        "ok": True,
                        "message": f"Đã thêm {len(created_ids)} tác vụ vào hàng đợi đăng bài.",
                        "content": content,
                        "image_paths": image_paths,
                        "image_url": generated_img_url,
                    })
                return

            if path == "/api/publish/campaigns":
                data = self._read_json_body()
                campaign_id = int(data.get("id") or 0)
                name = str(data.get("name", "")).strip()
                post_to_profile = bool(data.get("post_to_profile", False))
                auto_generate_image = bool(data.get("auto_generate_image", True))
                max_groups_per_keyword = max(1, min(25, int(data.get("max_groups_per_keyword") or 5)))
                topic = str(data.get("topic", "")).strip()
                purpose = str(data.get("purpose", "")).strip()
                default_content = str(data.get("default_content", "")).strip()

                raw_kw = data.get("group_keywords") or []
                group_keywords = (
                    [str(k).strip() for k in raw_kw if str(k).strip()]
                    if isinstance(raw_kw, list)
                    else [k.strip() for k in str(raw_kw).replace("\n", ",").split(",") if k.strip()]
                )
                raw_imgs = data.get("default_image_paths") or []
                default_image_paths = [str(p).strip() for p in raw_imgs if str(p).strip()]

                if not name:
                    self._send_json(
                        {"ok": False, "message": "Vui lòng nhập Tên chiến dịch."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                if not post_to_profile and not group_keywords:
                    self._send_json(
                        {"ok": False, "message": "Chiến dịch cần có ít nhất 1 Từ khóa tìm Group hoặc chọn Trang cá nhân."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                if not topic and not purpose and not default_content:
                    self._send_json(
                        {"ok": False, "message": "Vui lòng nhập Chủ đề hoặc Mục đích bài viết cho chiến dịch."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                db = _get_db()
                if campaign_id > 0:
                    db.update_publish_campaign(
                        campaign_id=campaign_id,
                        name=name,
                        post_to_profile=post_to_profile,
                        group_keywords=group_keywords,
                        max_groups_per_keyword=max_groups_per_keyword,
                        topic=topic,
                        purpose=purpose,
                        auto_generate_image=auto_generate_image,
                        default_content=default_content,
                        default_image_paths=default_image_paths,
                    )
                    saved = db.get_publish_campaign(campaign_id)
                    self._send_json({"ok": True, "message": f"Đã cập nhật chiến dịch '{name}'!", "campaign": saved})
                else:
                    new_id = db.create_publish_campaign(
                        name=name,
                        post_to_profile=post_to_profile,
                        group_keywords=group_keywords,
                        max_groups_per_keyword=max_groups_per_keyword,
                        topic=topic,
                        purpose=purpose,
                        auto_generate_image=auto_generate_image,
                        default_content=default_content,
                        default_image_paths=default_image_paths,
                    )
                    saved = db.get_publish_campaign(new_id)
                    self._send_json({"ok": True, "message": f"Đã lưu chiến dịch '{name}'!", "campaign": saved})
                return

            if path == "/api/publish/campaigns/run":
                data = self._read_json_body()
                campaign_id = int(data.get("id") or 0)
                run_now = bool(data.get("run_now", False))
                db = _get_db()
                camp = db.get_publish_campaign(campaign_id)
                if not camp:
                    self._send_json({"ok": False, "message": "Không tìm thấy chiến dịch."}, status=HTTPStatus.NOT_FOUND)
                    return

                group_keywords = [
                    k.strip() for k in str(camp.get("group_keywords") or "").replace("\n", ",").split(",") if k.strip()
                ]
                post_to_profile = bool(camp.get("post_to_profile"))
                max_groups = int(camp.get("max_groups_per_keyword") or 5)
                auto_generate_image = bool(camp.get("auto_generate_image"))
                topic = str(camp.get("topic") or "").strip()
                purpose = str(camp.get("purpose") or "").strip()

                content = str(camp.get("default_content") or "").strip()
                try:
                    image_paths = json.loads(camp.get("default_image_paths") or "[]")
                    if not isinstance(image_paths, list):
                        image_paths = []
                except Exception:
                    image_paths = []

                # Nếu chiến dịch dùng gợi ý (topic/purpose) thì AI tự sinh bài mới & ảnh mới mỗi lần chạy
                if topic or purpose:
                    settings = load_settings()
                    if not settings.gemini_api_keys:
                        if not content:
                            self._send_json(
                                {"ok": False, "message": "Thiếu GEMINI_API_KEY trong .env để chạy chiến dịch AI."},
                                status=HTTPStatus.BAD_REQUEST,
                            )
                            return
                    else:
                        agent = GeminiLeadAgent(
                            api_keys=settings.gemini_api_keys,
                            models=settings.gemini_models,
                            pricing_rules_path=_get_pricing_rules_path(),
                        )
                        generated = agent.generate_publish_post(
                            topic=topic,
                            purpose=purpose,
                            keywords=group_keywords,
                        )
                        content = generated.post_content
                        if auto_generate_image:
                            img_path = agent.generate_post_image(generated, GENERATED_IMAGES_DIR)
                            image_paths = [str(img_path)]

                if not content:
                    self._send_json(
                        {"ok": False, "message": "Chiến dịch chưa có nội dung hoặc chủ đề/mục đích."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                created_ids: list[int] = []
                if post_to_profile:
                    created_ids.append(
                        db.enqueue_publish_task("profile", "https://www.facebook.com/me", content, image_paths)
                    )
                for kw in dict.fromkeys(group_keywords):
                    created_ids.append(
                        db.enqueue_publish_task("keyword", kw, content, image_paths, max_groups=max_groups)
                    )

                db.record_campaign_run(campaign_id)
                if run_now:
                    if BOT_MANAGER.is_running():
                        msg = f"Đã kích hoạt chiến dịch '{camp['name']}' ({len(created_ids)} tác vụ). Bot đang chạy sẽ tự động thực thi!"
                    else:
                        BOT_MANAGER.start_publish_once()
                        msg = f"Đã kích hoạt chiến dịch '{camp['name']}' và bắt đầu đăng ngay!"
                else:
                    msg = f"Đã xếp {len(created_ids)} tác vụ từ chiến dịch '{camp['name']}' vào hàng đợi!"

                self._send_json({"ok": True, "message": msg})
                return

            if path == "/api/publish/campaigns/delete":
                data = self._read_json_body()
                campaign_id = int(data.get("id") or 0)
                if campaign_id <= 0:
                    self._send_json({"ok": False, "message": "ID chiến dịch không hợp lệ."}, status=HTTPStatus.BAD_REQUEST)
                    return
                db = _get_db()
                db.delete_publish_campaign(campaign_id)
                self._send_json({"ok": True, "message": "Đã xóa chiến dịch."})
                return

            if path == "/api/publish/delete":
                data = self._read_json_body()
                task_id = int(data.get("id", 0))
                if task_id <= 0:
                    self._send_json({"ok": False, "message": "ID tác vụ không hợp lệ."}, status=HTTPStatus.BAD_REQUEST)
                    return
                db = _get_db()
                db.delete_publish_task(task_id)
                self._send_json({"ok": True, "message": "Đã xóa tác vụ đăng bài."})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "message": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def main() -> None:
    parser = argparse.ArgumentParser(description="Web UI cho Facebook Lead Bot")
    parser.add_argument("--host", default="127.0.0.1", help="Địa chỉ bind (mặc định: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Cổng HTTP (mặc định: 8080)")
    args = parser.parse_args()

    BOT_MANAGER.hydrate_logs_on_boot()
    server = ThreadingHTTPServer((args.host, args.port), BotRequestHandler)
    print(f"Facebook Lead Bot Web UI đang chạy tại: http://{args.host}:{args.port}")

    def _shutdown(*_args) -> None:
        if BOT_MANAGER.is_running():
            BOT_MANAGER.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        if BOT_MANAGER.is_running():
            BOT_MANAGER.stop()
        server.server_close()


if __name__ == "__main__":
    main()
