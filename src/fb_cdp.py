"""Trình duyệt Chromium siêu nhẹ qua CDP trực tiếp (không cần Playwright Node.js driver ~126MB RAM).

Tối ưu riêng cho môi trường RAM thấp như Render Free (512MB):
- Khởi chạy trực tiếp `chrome-headless-shell` với `--single-process --no-zygote`.
- Giao tiếp qua Chrome DevTools Protocol (WebSocket thuần Python stdlib, không cần thư viện ngoài).
- Chặn ảnh/video/font/telemetry ngay tầng Network để giữ tổng RAM toàn container dưới 400MB.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import json
import logging
import os
import random
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger("fb-lead-bot")

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def find_chromium_binary() -> str | None:
    """Tìm binary `chrome-headless-shell` (ưu tiên) hoặc `chrome` đã cài sẵn của Playwright."""
    roots: list[str] = []
    env_path = os.getenv("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_path and env_path != "0":
        roots.append(env_path)
    roots.extend([
        "/ms-playwright",
        os.path.expanduser("~/.cache/ms-playwright"),
        "/root/.cache/ms-playwright",
    ])

    patterns = [
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium_headless_shell-*/chrome-*/headless_shell",
        "chromium-*/chrome-linux*/chrome",
    ]
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for pat in patterns:
            matches = sorted(glob.glob(os.path.join(root, pat)))
            for m in reversed(matches):
                if os.path.isfile(m) and os.access(m, os.X_OK):
                    return m

    for sys_bin in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if os.path.isfile(sys_bin) and os.access(sys_bin, os.X_OK):
            return sys_bin
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _load_cookies_for_cdp() -> list[dict[str, Any]]:
    """Đọc FB_COOKIES_B64 / FB_COOKIES_JSON và chuẩn hóa sang định dạng CDP Network.CookieParam."""
    raw_b64 = os.getenv("FB_COOKIES_B64", "").strip()
    raw_json = os.getenv("FB_COOKIES_JSON", "").strip()
    if not raw_b64 and not raw_json:
        return []
    try:
        raw = base64.b64decode(raw_b64).decode("utf-8") if raw_b64 else raw_json
        cookies = json.loads(raw)
        if not isinstance(cookies, list):
            return []
        same_site_map = {
            "strict": "Strict",
            "lax": "Lax",
            "none": "None",
            "no_restriction": "None",
            "unspecified": "Lax",
        }
        result: list[dict[str, Any]] = []
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            value = str(c.get("value") or "")
            domain = str(c.get("domain") or ".facebook.com").strip()
            if not name or "facebook.com" not in domain.lower():
                continue
            item: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": str(c.get("path") or "/"),
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", True)),
            }
            exp = c.get("expires") if c.get("expires") is not None else c.get("expirationDate")
            if exp is not None:
                try:
                    exp_num = float(exp)
                    if exp_num > 0:
                        item["expires"] = exp_num
                except (TypeError, ValueError):
                    pass
            ss = str(c.get("sameSite") or "").strip().lower()
            if ss in same_site_map:
                item["sameSite"] = same_site_map[ss]
                if item["sameSite"] == "None":
                    item["secure"] = True
            result.append(item)
        return result
    except Exception as exc:
        logger.warning("Không thể đọc FB_COOKIES cho CDP: %s", exc)
        return []


class _SimpleWS:
    """WebSocket client RFC 6455 siêu gọn bằng stdlib dùng riêng cho CDP loopback (127.0.0.1)."""

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        assert ws_url.startswith("ws://"), f"Unsupported WS URL: {ws_url}"
        rest = ws_url[5:]
        host_port, path = rest.split("/", 1)
        path = "/" + path
        host, port_str = host_port.split(":", 1)
        self._sock = socket.create_connection((host, int(port_str)), timeout=timeout)
        self._sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake đóng sớm.")
            buf += chunk
        header_part, self._extra = buf.split(b"\r\n\r\n", 1)
        if b"101 " not in header_part.splitlines()[0]:
            raise ConnectionError(f"CDP WebSocket handshake thất bại: {header_part!r}")

    def _recv_exact(self, n: int) -> bytes:
        data = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            data.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(data) < n:
            chunk = self._sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError("CDP WebSocket bị ngắt kết nối.")
            data.extend(chunk)
        return bytes(data)

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket nhận khung đóng.")
            if opcode == 0x9:  # Ping -> Pong
                self._send_pong(payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x8A, 0x80 | len(payload)])
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def set_timeout(self, timeout: float) -> None:
        self._sock.settimeout(max(1.0, float(timeout)))

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


class FacebookCdpBrowser:
    """Trình duyệt CDP trực tiếp cực nhẹ RAM để comment & gửi DM Facebook trên Render Free 512MB."""

    def __init__(
        self,
        proxy_server: str | None = None,
        screenshot_path: Path | None = Path("./data/playwright_screen.jpg"),
        enable_screenshot: bool = False,
    ) -> None:
        self.proxy_server = proxy_server
        self.screenshot_path = screenshot_path
        self.enable_screenshot = enable_screenshot
        self._proc: subprocess.Popen | None = None
        self._ws: _SimpleWS | None = None
        self._cmd_id = 0

    @classmethod
    def is_available(cls) -> bool:
        return find_chromium_binary() is not None and bool(_load_cookies_for_cdp())

    def _cdp(self, method: str, params: dict[str, Any] | None = None, timeout: float = 45.0) -> dict[str, Any]:
        assert self._ws is not None
        self._cmd_id += 1
        req_id = self._cmd_id
        self._ws.set_timeout(timeout)
        self._ws.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP {method} quá thời gian ({timeout:.0f}s).")
            self._ws.set_timeout(remaining)
            try:
                raw = self._ws.recv_text()
            except socket.timeout as exc:
                raise TimeoutError(f"CDP {method} quá thời gian ({timeout:.0f}s).") from exc
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} lỗi: {msg['error']}")
                return msg.get("result") or {}

    def _eval(self, expression: str, await_promise: bool = False, timeout: float = 45.0) -> Any:
        res = self._cdp(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            return None
        return (res.get("result") or {}).get("value")

    def _snap(self) -> None:
        if not self.enable_screenshot or not self.screenshot_path:
            return
        try:
            res = self._cdp("Page.captureScreenshot", {"format": "jpeg", "quality": 50}, timeout=10.0)
            b64 = res.get("data")
            if b64:
                self.screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.screenshot_path.with_suffix(".tmp.jpg")
                tmp.write_bytes(base64.b64decode(b64))
                os.replace(tmp, self.screenshot_path)
        except Exception:
            pass

    def __enter__(self) -> "FacebookCdpBrowser":
        binary = find_chromium_binary()
        if not binary:
            raise RuntimeError("Không tìm thấy binary chrome-headless-shell/chromium.")

        port = _pick_free_port()
        args = [binary]
        if "headless" not in os.path.basename(binary).lower():
            args.append("--headless=new")
        args.extend([
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
            "--disable-accelerated-2d-canvas",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--mute-audio",
            "--no-first-run",
            "--no-zygote",
            "--single-process",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=Translate,BackForwardCache,MediaRouter,OptimizationHints",
            "--blink-settings=imagesEnabled=false",
            "--js-flags=--max-old-space-size=160",
            "--window-size=1280,900",
            "--lang=vi-VN",
            f"--remote-debugging-port={port}",
            "about:blank",
        ])
        if self.proxy_server:
            args.insert(-1, f"--proxy-server={self.proxy_server}")

        self._proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Chờ CDP endpoint sẵn sàng
        ws_url = ""
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"chrome-headless-shell thoát sớm (code {self._proc.returncode}).")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=2) as resp:
                    tabs = json.loads(resp.read().decode("utf-8"))
                for t in tabs:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.25)

        if not ws_url:
            self.__exit__(None, None, None)
            raise RuntimeError("Không kết nối được tới CDP của chrome-headless-shell.")

        self._ws = _SimpleWS(ws_url, timeout=45.0)
        self._cdp("Network.enable")
        self._cdp(
            "Network.setBlockedURLs",
            {
                "urls": [
                    "*.jpg*",
                    "*.jpeg*",
                    "*.png*",
                    "*.gif*",
                    "*.webp*",
                    "*.avif*",
                    "*.svg*",
                    "*.ico*",
                    "*.mp4*",
                    "*.webm*",
                    "*.m4s*",
                    "*.mp3*",
                    "*.m4a*",
                    "*.woff*",
                    "*.woff2*",
                    "*.ttf*",
                    "*.otf*",
                    "*/ajax/bz*",
                    "*logging_client_events*",
                    "*graph.facebook.com/logging*",
                    "*/tr?*",
                ]
            },
        )
        self._cdp(
            "Network.setUserAgentOverride",
            {
                "userAgent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "acceptLanguage": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        cookies = _load_cookies_for_cdp()
        if cookies:
            self._cdp("Network.setCookies", {"cookies": cookies})
            logger.info("[CDP] Đã nạp %d cookie Facebook (không cần Node.js driver).", len(cookies))
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def _click_xy(self, x: float, y: float) -> None:
        for ev_type in ("mousePressed", "mouseReleased"):
            self._cdp(
                "Input.dispatchMouseEvent",
                {
                    "type": ev_type,
                    "x": float(x),
                    "y": float(y),
                    "button": "left",
                    "clickCount": 1,
                },
            )
            time.sleep(0.05)

    def _press_enter(self) -> None:
        self._cdp(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            },
        )
        time.sleep(0.05)
        self._cdp(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            },
        )

    def _insert_human_text(self, text: str) -> None:
        lines = text.split("\n")
        for idx, line in enumerate(lines):
            if line:
                chunk_size = 24
                for start in range(0, len(line), chunk_size):
                    self._cdp("Input.insertText", {"text": line[start : start + chunk_size]})
                    time.sleep(random.uniform(0.06, 0.16))
            if idx < len(lines) - 1:
                self._cdp(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "rawKeyDown",
                        "modifiers": 8,  # Shift
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                    },
                )
                self._cdp(
                    "Input.dispatchKeyEvent",
                    {
                        "type": "keyUp",
                        "modifiers": 8,
                        "key": "Enter",
                        "code": "Enter",
                        "windowsVirtualKeyCode": 13,
                    },
                )
                time.sleep(0.08)

    def _wait_page_ready(self, timeout_sec: float = 45.0) -> None:
        """Chờ DOM sẵn sàng (tránh gọi Runtime.evaluate dồn dập khi CPU Render đang parse JS Facebook)."""
        time.sleep(random.uniform(3.5, 5.0))
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                state = self._eval("document.readyState", timeout=60.0)
                if state in ("interactive", "complete"):
                    # Cho React thêm chút thời gian hydrate khung bình luận
                    time.sleep(random.uniform(2.0, 3.0))
                    return
            except TimeoutError:
                # Renderer đang bận parse JS nặng trên CPU thấp -> chờ tiếp nếu còn deadline
                pass
            time.sleep(1.5)

    def _is_logged_out_dom(self) -> bool:
        """Kiểm tra xem trang bài viết công khai có đang hiện form Đăng nhập (cookie hết hạn) không."""
        js = """(() => {
            const hasPass = !!document.querySelector('input[name="pass"]');
            const hasLoginForm = !!document.querySelector('form[action*="/login"]');
            return !!(hasPass || hasLoginForm);
        })()"""
        return bool(self._eval(js, timeout=30.0))

    def _try_join_group(self) -> bool:
        """Thử bấm nút 'Tham gia nhóm' / 'Join group' nếu tài khoản chưa tham gia group."""
        join_js = """(() => {
            const btns = Array.from(document.querySelectorAll('div[role="button"], a[role="button"]'));
            const exactTargets = ['tham gia nhóm', 'join group', 'tham gia', 'join'];
            const skipWords = ['đã tham gia', 'joined', 'hủy', 'cancel', 'ẩn danh', 'anonymous', 'đăng nhập', 'log in'];
            for (const b of btns) {
                const txt = ((b.innerText || b.getAttribute('aria-label') || '').trim()).toLowerCase();
                if (!txt || txt.length > 25) continue;
                if (skipWords.some(w => txt.includes(w))) continue;
                if (exactTargets.includes(txt)) {
                    const r = b.getBoundingClientRect();
                    if (r.width > 20 && r.height > 12) {
                        b.scrollIntoView({block: 'center'});
                        b.click();
                        return txt;
                    }
                }
            }
            return null;
        })()"""
        clicked_label = self._eval(join_js, timeout=30.0)
        if not clicked_label:
            return False

        logger.info("[CDP] Đã bấm nút '%s' để tham gia group.", clicked_label)
        time.sleep(random.uniform(2.5, 4.0))

        # Đóng popup câu hỏi duyệt thành viên nếu có
        has_q = self._eval(
            """(() => {
                const dialogs = Array.from(document.querySelectorAll('div[role="dialog"]'));
                return dialogs.some(d => {
                    const t = (d.innerText || '').toLowerCase();
                    return t.includes('trả lời câu hỏi') || t.includes('answer questions');
                });
            })()""",
            timeout=20.0,
        )
        if has_q:
            logger.info("[CDP] Group yêu cầu trả lời câu hỏi duyệt thành viên -> đóng popup.")
            self._cdp(
                "Input.dispatchKeyEvent",
                {"type": "rawKeyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
            )
            self._cdp(
                "Input.dispatchKeyEvent",
                {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
            )
            time.sleep(1.0)
            return False

        self._cdp("Page.reload", {"ignoreCache": False}, timeout=45.0)
        self._wait_page_ready(timeout_sec=40.0)
        return True

    def _diagnose_comment_page(self) -> str:
        """Thu thập thông tin chẩn đoán ngắn gọn khi không tìm thấy ô bình luận."""
        js = """(() => {
            const textboxes = Array.from(document.querySelectorAll('div[role="textbox"], [contenteditable="true"]'))
                .map(el => (el.getAttribute('aria-label') || el.tagName || '').slice(0, 40))
                .slice(0, 5);
            const hasJoin = Array.from(document.querySelectorAll('div[role="button"]')).some(b => {
                const t = (b.innerText || '').trim().toLowerCase();
                return t === 'tham gia nhóm' || t === 'join group';
            });
            return {
                ready: document.readyState,
                textboxes: textboxes,
                hasJoin: hasJoin,
                bodyLen: (document.body && document.body.innerText || '').length,
            };
        })()"""
        try:
            info = self._eval(js, timeout=20.0)
            if isinstance(info, dict):
                return (
                    f"ready={info.get('ready')} | bodyLen={info.get('bodyLen')} "
                    f"| hasJoin={info.get('hasJoin')} | textboxes={info.get('textboxes')}"
                )
        except Exception:
            pass
        return "no-diag"

    def _find_and_focus_comment_box(self, timeout_sec: float = 35.0, min_attempts: int = 4) -> dict[str, Any] | None:
        """Tìm ô nhập bình luận trên DOM, scroll vào tầm nhìn và trả về tọa độ tâm (x, y)."""
        find_js = """(() => {
            const selectors = [
                'div[role="textbox"][aria-label*="Viết bình luận" i]',
                'div[role="textbox"][aria-label*="Bình luận dưới tên" i]',
                'div[role="textbox"][aria-label*="Write a comment" i]',
                'div[role="textbox"][aria-label*="Comment as" i]',
                'div[role="textbox"][aria-label*="bình luận" i]',
                'div[role="textbox"][aria-label*="comment" i]',
                'div[role="textbox"][contenteditable="true"]',
                'form [contenteditable="true"]'
            ];
            for (const sel of selectors) {
                const nodes = Array.from(document.querySelectorAll(sel));
                for (const el of nodes) {
                    const label = (el.getAttribute('aria-label') || '').toLowerCase();
                    if (label.includes('tìm kiếm') || label.includes('search')) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 40 && rect.height > 10) {
                        el.scrollIntoView({block: 'center'});
                        const r2 = el.getBoundingClientRect();
                        return { x: r2.left + r2.width / 2, y: r2.top + r2.height / 2, label };
                    }
                }
            }
            return null;
        })()"""

        click_comment_btn_js = """(() => {
            const byAria = Array.from(document.querySelectorAll(
                'div[role="button"][aria-label*="Bình luận" i], ' +
                'div[role="button"][aria-label*="Viết bình luận" i], ' +
                'div[role="button"][aria-label*="Leave a comment" i], ' +
                'div[role="button"][aria-label*="Comment" i]'
            ));
            for (const b of byAria) {
                const r = b.getBoundingClientRect();
                if (r.width > 20 && r.height > 12) {
                    b.scrollIntoView({block: 'center'});
                    b.click();
                    return 'aria';
                }
            }
            const byText = Array.from(document.querySelectorAll('div[role="button"]'));
            for (const b of byText) {
                const t = (b.innerText || '').trim().toLowerCase();
                if (t === 'bình luận' || t === 'comment' || t === 'viết bình luận') {
                    const r = b.getBoundingClientRect();
                    if (r.width > 20 && r.height > 12) {
                        b.scrollIntoView({block: 'center'});
                        b.click();
                        return 'text';
                    }
                }
            }
            window.scrollBy(0, 650);
            return 'scroll';
        })()"""

        deadline = time.monotonic() + timeout_sec
        attempt = 0
        tried_btn = False
        while attempt < min_attempts or time.monotonic() < deadline:
            attempt += 1
            found = self._eval(find_js, timeout=45.0)
            if isinstance(found, dict) and "x" in found:
                return found

            if not tried_btn:
                self._eval(click_comment_btn_js, timeout=30.0)
                tried_btn = True
                time.sleep(2.5)
            else:
                self._eval("window.scrollBy(0, 450)", timeout=20.0)
                time.sleep(2.0)

            if attempt >= 6:
                break
        return None

    def comment_on_post(self, post_url: str, comment_text: str) -> bool:
        """Mở bài viết bằng CDP siêu nhẹ và gửi bình luận."""
        try:
            logger.info("[CDP] Đang mở bài viết để bình luận: %s", post_url)
            self._cdp("Page.navigate", {"url": post_url}, timeout=60.0)
            self._wait_page_ready(timeout_sec=45.0)
            self._snap()

            current_url = str(self._eval("window.location.href", timeout=45.0) or "")
            if "login" in current_url.lower() or "checkpoint" in current_url.lower():
                logger.error(
                    "[CDP] Facebook chuyển hướng sang trang đăng nhập/checkpoint (%s) -> cần cập nhật FB_COOKIES_B64.",
                    current_url,
                )
                return False

            if self._is_logged_out_dom():
                logger.error(
                    "[CDP] Trang bài viết hiện form Đăng nhập (cookie Facebook hết hạn hoặc không hợp lệ tại %s) -> cần cập nhật FB_COOKIES_B64.",
                    current_url,
                )
                return False

            box = self._find_and_focus_comment_box(timeout_sec=35.0, min_attempts=4)
            if not box:
                if self._try_join_group():
                    box = self._find_and_focus_comment_box(timeout_sec=25.0, min_attempts=3)

            if not box:
                title = str(self._eval("document.title", timeout=20.0) or "")[:80]
                diag = self._diagnose_comment_page()
                logger.warning(
                    "[CDP] Không tìm thấy ô bình luận tại %s (URL: %s | title: %s | %s).",
                    post_url,
                    current_url,
                    title,
                    diag,
                )
                self._snap()
                return False

            self._click_xy(box["x"], box["y"])
            time.sleep(random.uniform(0.7, 1.3))
            self._insert_human_text(comment_text)
            time.sleep(random.uniform(0.8, 1.5))
            self._snap()
            self._press_enter()
            time.sleep(random.uniform(2.0, 3.0))

            # Fallback: nếu Enter chưa gửi (nút submit vẫn bật), thử bấm nút Gửi/Bình luận
            self._eval(
                """(() => {
                    const submitBtn = document.querySelector(
                        '#focused-state-composer-submit div[role="button"]:not([aria-disabled="true"]), ' +
                        'div[role="button"][aria-label="Bình luận"]:not([aria-disabled="true"]), ' +
                        'div[role="button"][aria-label="Comment"]:not([aria-disabled="true"])'
                    );
                    if (submitBtn) {
                        const r = submitBtn.getBoundingClientRect();
                        if (r.width > 12 && r.height > 12) {
                            submitBtn.click();
                            return true;
                        }
                    }
                    return false;
                })()""",
                timeout=20.0,
            )
            time.sleep(random.uniform(2.5, 4.0))
            self._snap()
            return True
        except Exception as exc:
            logger.warning("[CDP] Lỗi khi bình luận bài %s: %s", post_url, exc)
            return False

    def send_direct_message(self, author_profile_url: str, message_text: str) -> bool:
        """Mở trang cá nhân bằng CDP siêu nhẹ, bấm Nhắn tin và gửi tin nhắn mở đầu."""
        if not author_profile_url:
            return False
        try:
            logger.info("[CDP] Đang mở trang cá nhân để gửi DM: %s", author_profile_url)
            self._cdp("Page.navigate", {"url": author_profile_url}, timeout=60.0)
            self._wait_page_ready(timeout_sec=40.0)

            current_url = str(self._eval("window.location.href", timeout=45.0) or "")
            if "login" in current_url.lower() or "checkpoint" in current_url.lower() or self._is_logged_out_dom():
                logger.error("[CDP] Bị chuyển hướng login/checkpoint khi gửi DM (%s).", current_url)
                return False

            click_msg_js = """(() => {
                const btns = Array.from(document.querySelectorAll(
                    'div[role="button"][aria-label="Nhắn tin"], ' +
                    'div[role="button"][aria-label="Message"], ' +
                    'a[aria-label="Nhắn tin"], a[aria-label="Message"]'
                ));
                for (const b of btns) {
                    const r = b.getBoundingClientRect();
                    if (r.width > 20 && r.height > 12) {
                        b.click();
                        return true;
                    }
                }
                return false;
            })()"""

            clicked = False
            for _ in range(8):
                if self._eval(click_msg_js):
                    clicked = True
                    break
                time.sleep(1.0)
            if not clicked:
                return False

            time.sleep(random.uniform(2.0, 3.5))

            find_chat_js = """(() => {
                const boxes = Array.from(document.querySelectorAll(
                    'div[role="textbox"][aria-label*="Tin nhắn" i], ' +
                    'div[role="textbox"][aria-label*="Message" i]'
                ));
                for (let i = boxes.length - 1; i >= 0; i--) {
                    const r = boxes[i].getBoundingClientRect();
                    if (r.width > 40 && r.height > 12) {
                        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
                    }
                }
                return null;
            })()"""

            chat_box = None
            for _ in range(10):
                res = self._eval(find_chat_js)
                if isinstance(res, dict) and "x" in res:
                    chat_box = res
                    break
                time.sleep(1.0)
            if not chat_box:
                return False

            self._click_xy(chat_box["x"], chat_box["y"])
            time.sleep(random.uniform(0.6, 1.2))
            self._insert_human_text(message_text)
            time.sleep(random.uniform(0.8, 1.4))
            self._press_enter()
            time.sleep(random.uniform(2.5, 4.0))
            return True
        except Exception as exc:
            logger.warning("[CDP] Lỗi khi gửi DM tới %s: %s", author_profile_url, exc)
            return False
