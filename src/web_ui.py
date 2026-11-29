"""Giao diện web quản lý Facebook Lead Bot: điều khiển tiến trình, xem log live và chỉnh rule/cài đặt."""

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"
LOG_FILE = PROJECT_ROOT / "data" / "bot.log"
SCREEN_FILE = PROJECT_ROOT / "data" / "playwright_screen.jpg"
ENV_FILE = PROJECT_ROOT / ".env"

EDITABLE_ENV_KEYS = [
    "GEMINI_API_KEY",
    "GEMINI_API_KEYS",
    "GEMINI_MODEL",
    "GEMINI_MODELS",
    "GROUP_URLS",
    "GROUP_SEARCH_KEYWORDS",
    "MAX_GROUPS_PER_KEYWORD",
    "MAX_COMMENTS_PER_DAY",
    "MAX_DMS_PER_DAY",
    "SCAN_INTERVAL_MIN_SEC",
    "SCAN_INTERVAL_MAX_SEC",
    "HEADLESS",
    "PROXY_SERVER",
]


class BotProcessManager:
    """Quản lý vòng đời tiến trình chạy ngầm của `python -u -m src.main`."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._log_handle = None
        self._started_at: float | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._is_running_unlocked()

    def _is_running_unlocked(self) -> bool:
        if self._proc is None:
            return False
        if self._proc.poll() is not None:
            self._cleanup_unlocked()
            return False
        return True

    def _cleanup_unlocked(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None
        self._proc = None
        self._started_at = None

    def status(self) -> dict:
        with self._lock:
            running = self._is_running_unlocked()
            return {
                "running": running,
                "pid": self._proc.pid if running and self._proc else None,
                "uptime_sec": int(time.time() - self._started_at) if running and self._started_at else 0,
            }

    def start(self) -> dict:
        with self._lock:
            if self._is_running_unlocked():
                return {"ok": False, "message": "Bot đang chạy rồi.", "status": self.status_unlocked()}

            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = open(self.log_path, "a", encoding="utf-8", buffering=1)
            self._log_handle.write(f"\n=== Khởi chạy bot lúc {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")

            self._proc = subprocess.Popen(
                [sys.executable, "-u", "-m", "src.main"],
                cwd=str(PROJECT_ROOT),
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            self._started_at = time.time()
            return {"ok": True, "message": "Đã khởi chạy bot.", "status": self.status_unlocked()}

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

            pid = self._proc.pid
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
                self._proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
                self._proc.wait(timeout=3)
            except ProcessLookupError:
                pass

            if self._log_handle is not None:
                self._log_handle.write(f"=== Đã dừng bot lúc {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            self._cleanup_unlocked()
            return {"ok": True, "message": "Đã dừng bot.", "status": self.status_unlocked()}

    def read_logs(self, tail: int = 250) -> list[str]:
        if not self.log_path.exists():
            return []
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
            return [line.rstrip("\r\n") for line in deque(f, maxlen=tail)]

    def clear_logs(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("")


BOT_MANAGER = BotProcessManager(LOG_FILE)


def _get_pricing_rules_path() -> Path:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    raw_path = (env_vals.get("PRICING_RULES_PATH") or "./pricing_rules.txt").strip()
    path = Path(raw_path)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


def _get_db_path() -> Path:
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    raw_path = (env_vals.get("DB_PATH") or "./data/leads.db").strip()
    path = Path(raw_path)
    return path if path.is_absolute() else (PROJECT_ROOT / path)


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
    db_path = _get_db_path()
    env_vals = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    max_comments = int((env_vals.get("MAX_COMMENTS_PER_DAY") or "10").strip() or 10)
    max_dms = int((env_vals.get("MAX_DMS_PER_DAY") or "8").strip() or 8)

    summary = {
        "today_comments": 0,
        "today_dms": 0,
        "max_comments_per_day": max_comments,
        "max_dms_per_day": max_dms,
        "total_posts": 0,
        "total_leads": 0,
        "recent_leads": [],
    }
    if not db_path.exists():
        return summary

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        today = date.today().isoformat()
        row = conn.execute(
            "SELECT comments_count, dms_count FROM daily_stats WHERE stat_date = ?",
            (today,),
        ).fetchone()
        if row:
            summary["today_comments"] = row["comments_count"]
            summary["today_dms"] = row["dms_count"]

        counts = conn.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(is_lead), 0) AS leads FROM posts"
        ).fetchone()
        if counts:
            summary["total_posts"] = counts["total"]
            summary["total_leads"] = counts["leads"]

        rows = conn.execute(
            """
            SELECT post_url, author_name, content, is_lead, reason, commented, dm_sent,
                   post_time, comment_text, comment_status, commented_at, created_at
            FROM posts
            ORDER BY is_lead DESC, created_at DESC
            LIMIT 25
            """
        ).fetchall()
        summary["recent_leads"] = [dict(r) for r in rows]
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return summary


class BotRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler phục vụ giao diện web và REST API nội bộ."""

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, payload: dict | list, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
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

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "message": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def main() -> None:
    parser = argparse.ArgumentParser(description="Web UI cho Facebook Lead Bot")
    parser.add_argument("--host", default="127.0.0.1", help="Địa chỉ bind (mặc định: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Cổng HTTP (mặc định: 8080)")
    args = parser.parse_args()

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
