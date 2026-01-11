import argparse
import hashlib
import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import parse_qsl
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

try:
    from playwright_stealth import stealth_sync
except Exception:
    stealth_sync = None

FAST_MODE = os.environ.get("KRX_FAST_MODE", "1").strip() == "1"


def _maybe_sleep(seconds: float) -> None:
    if FAST_MODE:
        return
    time.sleep(seconds)


def _maybe_wait(page, ms: int) -> None:
    if FAST_MODE:
        return
    try:
        page.wait_for_timeout(ms)
    except Exception:
        pass


def _parse_bld_path(bld: str) -> tuple[str, str]:
    # bld format: "dbms/MDC/STAT/standard/MDCSTAT01501"
    parts = bld.strip("/").split("/")
    tail = parts[-1] if parts else bld
    folder = parts[-2] if len(parts) >= 2 else "standard"
    return folder, tail


def _make_referer(bld: str) -> str:
    folder, tail = _parse_bld_path(bld)
    return f"https://data.krx.co.kr/contents/MDC/STAT/{folder}/{tail}.cmd"


def _bld_keywords(bld: str) -> list[str]:
    _, tail = _parse_bld_path(bld)
    mapping = {
        "MDCSTAT01501": ["전종목 시세", "전종목시세", "종목시세"],
        "MDCSTAT02401": ["투자자별 거래실적", "투자자별 매매", "투자자별", "투자자"],
        "MDCSTAT01901": ["상장주식수", "상장 종목", "상장종목"],
        "MDCSTAT10301": ["공매도", "공매도 종합", "공매도 거래"],
    }
    return mapping.get(tail, [])


def _bld_tab_labels(bld: str) -> list[str]:
    _, tail = _parse_bld_path(bld)
    mapping = {
        "MDCSTAT01501": ["[12001] 전종목 시세", "전종목 시세", "전종목시세"],
        "MDCSTAT02401": ["[12008] 투자자별 거래실적", "투자자별 거래실적", "투자자별 매매"],
        "MDCSTAT01901": ["상장주식수", "상장 종목", "상장종목"],
        "MDCSTAT10301": ["공매도", "공매도 종합", "공매도 거래"],
    }
    return mapping.get(tail, [])


def _bld_env_menu_id(bld: str) -> str:
    _, tail = _parse_bld_path(bld)
    mapping = {
        "MDCSTAT01501": "KRX_MENU_ID_PRICE",
        "MDCSTAT02401": "KRX_MENU_ID_INVESTOR",
        "MDCSTAT01901": "KRX_MENU_ID_SHARES",
        "MDCSTAT10301": "KRX_MENU_ID_SHORT",
    }
    env_key = mapping.get(tail, "")
    if not env_key:
        return ""
    env_val = os.environ.get(env_key, "").strip()
    if env_val:
        return env_val
    # Defaults discovered from live MDC DOM (user session).
    defaults = {
        "MDCSTAT01501": "MDC0201020101",  # 전종목 시세
        "MDCSTAT02401": "MDC0201020301",  # 투자자별 거래실적
    }
    return defaults.get(tail, "")


def _blocked_menu_ids() -> list[str]:
    raw = os.environ.get("KRX_BLOCK_MENU_IDS", "MDC0201080101")
    return [val.strip().upper() for val in raw.split(",") if val.strip()]


def _is_blocked_menu_url(url: str) -> bool:
    if not url:
        return False
    upper = url.upper()
    for menu_id in _blocked_menu_ids():
        if menu_id and menu_id in upper:
            return True
    return False


def _bld_form_prefix(bld: str) -> str:
    _, tail = _parse_bld_path(bld)
    if len(tail) > 2 and tail[-2:].isdigit():
        return tail[:-2]
    return tail


def _bld_module_name(bld: str) -> str:
    prefix = _bld_form_prefix(bld)
    if not prefix:
        return ""
    return f"{prefix}_0"


def _extract_bld_from_body(body: str | None) -> str:
    if not body:
        return ""
    raw = str(body)
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("bld"):
                return str(data.get("bld"))
        except Exception:
            pass
    try:
        params = dict(parse_qsl(raw, keep_blank_values=True))
    except Exception:
        return ""
    return str(params.get("bld") or "")


def _is_non_trading_day(date_str: str) -> bool:
    try:
        dt = datetime.strptime(date_str, "%Y%m%d")
    except Exception:
        return False
    if dt.weekday() >= 5:
        return True
    # Minimal holiday guard: New Year's Day.
    return dt.strftime("%m%d") == "0101"


def _find_whale_exe() -> str | None:
    env_val = os.environ.get("WHALE_EXE")
    if env_val:
        env_path = Path(env_val)
        if env_path.exists():
            return str(env_path)
    candidates = [
        Path(r"C:\Program Files\Naver\Naver Whale\Application\whale.exe"),
        Path(r"C:\Program Files (x86)\Naver\Naver Whale\Application\whale.exe"),
    ]
    for path in candidates:
        if path.exists():
            return str(path)
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_cdp(port: int, timeout_sec: float = 15.0) -> None:
    endpoint = f"http://127.0.0.1:{port}/json/version"
    deadline = time.time() + timeout_sec
    last_err = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(endpoint, timeout=2) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", "replace"))
            if data.get("webSocketDebuggerUrl"):
                return
        except Exception as exc:
            last_err = exc
            _maybe_sleep(0.2)
    raise RuntimeError(f"CDP not ready on port {port}: {last_err}")


class KRXMDCScanner:
    def __init__(self, sleep_sec: float = 1.2):
        sleep_env = os.environ.get("KRX_SLEEP_SEC", "").strip()
        if sleep_env:
            try:
                sleep_sec = float(sleep_env)
            except ValueError:
                pass
        self.base_urls: list[str] = [
            "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd",
            "https://data.krx.co.kr/comm/bldModeur/getJsonData.cmd",
        ]
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        }
        self.sleep_sec = sleep_sec
        # Non-headless Whale browser: keep session + execute POST in page context.
        self._whale_proc = None
        self._req_templates: dict[str, dict[str, object]] = {}
        self.capture_mode = False
        self.manual_page = False
        self.play = sync_playwright().start()
        self.template_dir: Path | None = None
        self.log_dir: Path | None = None
        self.log_stages = os.environ.get("KRX_LOG_STAGES", "1").strip() == "1"
        port_env = os.environ.get("WHALE_REMOTE_DEBUG_PORT", "9222")
        try:
            port = int(port_env)
        except ValueError as exc:
            raise RuntimeError("WHALE_REMOTE_DEBUG_PORT must be an integer") from exc
        _wait_for_cdp(port, timeout_sec=20.0)
        self.browser = self.play.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        if self.browser.contexts:
            self.context = self.browser.contexts[0]
        else:
            self.context = self.browser.new_context(
                user_agent=self.headers["User-Agent"],
                viewport=None,
            )
        self.referrer = (
            "https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId=MDC0201020101"
        )
        self._keepalive_last = 0.0
        try:
            self._keepalive_interval = float(
                os.environ.get("KRX_KEEPALIVE_SEC", "600").strip()
            )
        except ValueError:
            self._keepalive_interval = 600.0
        self.page = self._select_existing_page()
        if _is_blocked_menu_url(self.page.url or ""):
            self._safe_goto(self.referrer, wait_until="domcontentloaded", referer=self.referrer)
        try:
            self.headers["User-Agent"] = self.page.evaluate("() => navigator.userAgent")
        except Exception:
            pass
        try:
            self.page.bring_to_front()
        except Exception:
            pass
        self.page.on("dialog", lambda dialog: dialog.accept())
        if stealth_sync:
            stealth_sync(self.page)
        self._capture_active = False
        self._capture_target = ""
        self._capture_since = 0.0
        self._captured_request: dict[str, object] | None = None
        self.last_capture_error = ""
        self.capture_debug = ""
        self._net_capture_active = False
        self._net_capture_target = ""
        self._net_capture_since = 0.0
        self._net_captured_response: dict[str, object] | None = None
        self._net_hooks_installed = False
        self._net_capture_menu_id = ""
        self._net_last_seen: dict[str, object] = {}
        self._net_recent: list[dict[str, object]] = []
        self.net_debug = ""
        self.last_response_meta: dict[str, object] = {}
        self._mdi_reset_done = False
        self.login_ok = False
        self.login_error = ""
        self.login_error_url = ""
        self.login_error_detail = ""
        try:
            self.context.on("request", self._handle_request)
        except Exception:
            pass
        self._install_network_hooks()
        self.login_ok = self._wait_for_login()
        if not self.login_ok:
            print("[login] 로그인 확인 실패. 수집을 중단합니다.")
        self.data_frame = self._select_data_frame()
        if self.data_frame:
            print(f"[frame] using {self.data_frame.url}")

    def _log_stage(self, date_str: str, key: str, msg: str) -> None:
        if not self.log_dir or not self.log_stages:
            return
        try:
            _log_info(self.log_dir, date_str, key, msg)
        except Exception:
            return

    def _maybe_keepalive(self) -> None:
        if self._keepalive_interval <= 0:
            return
        now = time.time()
        if now - self._keepalive_last < self._keepalive_interval:
            return
        script = """
        () => {
            const labels = ["연장", "연장하기", "세션 연장"];
            const nodes = Array.from(document.querySelectorAll("button, a, span, div"));
            for (const node of nodes) {
                const text = (node.innerText || "").trim();
                if (!text) continue;
                if (!labels.some((l) => text.includes(l))) continue;
                try { node.click(); return true; } catch (e) {}
            }
            return false;
        }
        """
        clicked = False
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    if frame.evaluate(script):
                        clicked = True
                        self._keepalive_last = now
                        break
                except PlaywrightError:
                    continue
            if clicked:
                break
        if self.log_dir:
            try:
                _log_info(self.log_dir, "RUN", "keepalive", "clicked" if clicked else "not_found")
            except Exception:
                pass

    def _pick_page_for_bld(self, bld: str):
        target = _make_referer(bld)
        tail = target.rsplit("/", 1)[-1].replace(".cmd", "")
        pages = list(self.context.pages)
        for page in reversed(pages):
            url = page.url or ""
            if _is_blocked_menu_url(url):
                continue
            if target in url or tail in url:
                return page
        for page in reversed(pages):
            url = page.url or ""
            if "data.krx.co.kr" in url and not _is_blocked_menu_url(url):
                return page
        return self.page

    def _pick_active_page(self):
        pages = list(self.context.pages)
        for page in reversed(pages):
            try:
                if page.evaluate("() => document.hasFocus()"):
                    return page
            except PlaywrightError:
                continue
        return None

    def _wait_for_request(self, page, url_substring: str, timeout_sec: float = 60.0):
        found = {}

        def _handler(req):
            try:
                if url_substring in req.url:
                    found["req"] = req
            except Exception:
                return

        try:
            page.on("request", _handler)
        except Exception:
            return None
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if "req" in found:
                break
            _maybe_sleep(0.1)
        try:
            page.off("request", _handler)
        except Exception:
            pass
        return found.get("req")

    def _wait_for_request_context(self, url_substring: str, timeout_sec: float = 60.0):
        found = {}

        def _handler(req):
            try:
                if url_substring in req.url:
                    found["req"] = req
            except Exception:
                return

        try:
            self.context.on("request", _handler)
        except Exception:
            return None
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if "req" in found:
                break
            _maybe_sleep(0.1)
        try:
            self.context.off("request", _handler)
        except Exception:
            pass
        return found.get("req")

    def _load_login_credentials(self) -> tuple[str | None, str | None]:
        user = os.environ.get("KRX_USER", "").strip()
        pass_file = os.environ.get("KRX_PASS_FILE", "").strip()
        if not user or not pass_file:
            self.login_error = "missing_credentials"
            return None, None
        pass_path = Path(pass_file)
        password = _read_first_line(pass_path)
        if not password:
            print("[login] KRX_PASS_FILE 읽기 실패 또는 비어 있음")
            self.login_error = "password_file_empty"
            return None, None
        return user, password

    def _detect_logged_in(self, page) -> bool:
        try:
            return bool(
                page.evaluate(
                    """
                    () => {
                        const text = (document.body && document.body.innerText) || "";
                        return text.includes("로그아웃") || text.includes("마이페이지");
                    }
                    """
                )
            )
        except Exception:
            return False

    def _any_logged_in(self) -> bool:
        for page in self.context.pages:
            if self._detect_logged_in(page):
                return True
        return False

    def _wait_for_login(self) -> bool:
        if os.environ.get("KRX_SKIP_LOGIN_WAIT", "0").strip() == "1":
            print("[login] 로그인 대기 생략 (KRX_SKIP_LOGIN_WAIT=1)")
            return True
        if self._any_logged_in():
            return True
        try:
            self._ensure_krx_page()
        except Exception:
            pass
        timeout_sec = int(os.environ.get("KRX_LOGIN_TIMEOUT_SEC", "600"))
        print("[login] 브라우저에서 로그인 완료될 때까지 대기합니다.")
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._any_logged_in():
                return True
            _maybe_sleep(2)
        self.login_error = "login_timeout"
        self.login_error_detail = self._collect_login_diagnostics()
        return False

    def _is_not_found_page(self, page) -> bool:
        try:
            return bool(
                page.evaluate(
                    """
                    () => {
                        const text = (document.body && document.body.innerText) || "";
                        return text.includes("요청하신 페이지는 존재하지 않습니다");
                    }
                    """
                )
            )
        except Exception:
            return False

    def _find_login_frame(self, page):
        user_selectors = [
            "input[name='userId']",
            "input#userId",
            "input[name='userid']",
            "input#userid",
            "input[name='id']",
            "input#id",
            "input[name='loginId']",
            "input#loginId",
        ]
        pass_selectors = [
            "input[name='password']",
            "input#password",
            "input[name='passwd']",
            "input#passwd",
            "input[name='userPw']",
            "input#userPw",
            "input[name='pw']",
            "input#pw",
            "input[type='password']",
        ]
        for frame in page.frames:
            for user_sel in user_selectors:
                try:
                    if frame.query_selector(user_sel):
                        for pass_sel in pass_selectors:
                            try:
                                if frame.query_selector(pass_sel):
                                    return frame, user_sel, pass_sel
                            except Exception:
                                continue
                        return frame, user_sel, None
                except Exception:
                    continue
        return None, None, None

    def _find_login_frame_in_context(self):
        for page in reversed(self.context.pages):
            frame, user_sel, pass_sel = self._find_login_frame(page)
            if frame and user_sel and pass_sel:
                return page, frame, user_sel, pass_sel
        return None, None, None, None

    def _extract_login_url(self, page) -> str | None:
        try:
            data = page.evaluate(
                """
                () => {
                    const nodes = Array.from(document.querySelectorAll("a[href]"));
                    for (const node of nodes) {
                        const text = (node.innerText || "").trim();
                        const href = node.href || "";
                        if (text.includes("로그인") || href.toLowerCase().includes("login")) {
                            return href;
                        }
                    }
                    return "";
                }
                """
            )
        except Exception:
            return None
        if isinstance(data, str) and data.strip():
            return data.strip()
        return None

    def _trigger_login_action(self, page) -> bool:
        try:
            return bool(
                page.evaluate(
                    """
                    () => {
                        const items = Array.from(
                            document.querySelectorAll(
                                "a, button, input[type='button'], input[type='submit']"
                            )
                        );
                        const btn = items.find((el) => {
                            const text = (el.innerText || el.value || "").trim();
                            return text.includes("로그인");
                        });
                        if (btn) {
                            btn.click();
                            return true;
                        }
                        if (typeof window.fnLogin === "function") {
                            window.fnLogin();
                            return true;
                        }
                        if (typeof window.goLogin === "function") {
                            window.goLogin();
                            return true;
                        }
                        return false;
                    }
                    """
                )
            )
        except Exception:
            return False

    def _collect_login_diagnostics(self) -> str:
        pages = []
        for page in self.context.pages:
            try:
                pages.append(page.url)
            except Exception:
                continue
        return "pages=" + ",".join(pages[:6])

    def _try_auto_login(self) -> bool:
        user, password = self._load_login_credentials()
        if not user or not password:
            return False
        login_entry_urls = [
            "https://data.krx.co.kr/",
            "https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd",
        ]
        login_page = self.page
        last_entry_url = ""
        for url in login_entry_urls:
            try:
                self._safe_goto(url, wait_until="domcontentloaded", referer="https://data.krx.co.kr/")
            except Exception:
                pass
            try:
                _maybe_wait(self.page, 2500)
            except Exception:
                pass
            if self._is_not_found_page(self.page):
                continue
            login_page = self.page
            last_entry_url = url
            break
        if not last_entry_url:
            self.login_error = "entry_not_found"
            try:
                self.login_error_url = self.page.url
            except Exception:
                self.login_error_url = ""
            self.login_error_detail = self._collect_login_diagnostics()
            return False
        if self._detect_logged_in(self.page):
            return True

        login_url = self._extract_login_url(login_page)
        if login_url:
            try:
                self._safe_goto(login_url, wait_until="domcontentloaded", referer=last_entry_url)
                _maybe_wait(self.page, 2500)
                login_page = self.page
            except Exception:
                pass

        try:
            with self.context.expect_page(timeout=2000) as page_info:
                self._trigger_login_action(login_page)
            login_page = page_info.value
            self.page = login_page
            try:
                self.page.bring_to_front()
            except Exception:
                pass
            _maybe_wait(self.page, 2500)
        except Exception:
            try:
                self._trigger_login_action(login_page)
                _maybe_wait(login_page, 2500)
            except Exception:
                pass

        page_found, target_frame, user_sel, pass_sel = self._find_login_frame_in_context()
        if page_found:
            login_page = page_found
            self.page = page_found
        if not target_frame or not user_sel or not pass_sel:
            self.login_error = "login_form_not_found"
            try:
                self.login_error_url = login_page.url
            except Exception:
                self.login_error_url = ""
            self.login_error_detail = self._collect_login_diagnostics()
            return False

        try:
            target_frame.fill(user_sel, user)
            target_frame.fill(pass_sel, password)
        except Exception:
            self.login_error = "login_form_fill_failed"
            return False

        clicked = False
        try:
            clicked = bool(
                target_frame.evaluate(
                    """
                    () => {
                        const items = Array.from(
                            document.querySelectorAll(
                                "button, input[type='submit'], input[type='button'], a"
                            )
                        );
                        const btn = items.find((el) => {
                            const text = (el.innerText || el.value || "").trim();
                            return text.includes("로그인");
                        });
                        if (btn) {
                            btn.click();
                            return true;
                        }
                        return false;
                    }
                    """
                )
            )
        except Exception:
            clicked = False
        if not clicked:
            try:
                target_frame.press(pass_sel, "Enter")
            except Exception:
                self.login_error = "login_submit_failed"
                return False
        try:
            _maybe_wait(login_page, 1500)
        except Exception:
            pass
        try:
            self._safe_goto(
                "https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd",
                wait_until="domcontentloaded",
                referer="https://data.krx.co.kr/",
            )
        except Exception:
            pass
        try:
            _maybe_wait(self.page, 1200)
        except Exception:
            pass
        if self._detect_logged_in(self.page):
            return True
        self.login_error = "login_failed"
        try:
            self.login_error_url = self.page.url
        except Exception:
            self.login_error_url = ""
        return False

    def _handle_request(self, request) -> None:
        try:
            if not self._capture_active or self._captured_request is not None:
                return
            url = request.url
            if "getJsonData" not in url:
                return
            try:
                body = request.post_data
                if callable(body):
                    body = body()
            except Exception:
                body = None
            params = None
            if not body:
                try:
                    query = url.split("?", 1)[1]
                except Exception:
                    query = ""
                if query:
                    body = query
            if body:
                try:
                    params = dict(parse_qsl(body, keep_blank_values=True))
                except Exception:
                    params = None
            target = self._capture_target or ""
            if target:
                if params and params.get("bld") and params.get("bld") != target:
                    return
                elif (not params or "bld" not in params) and f"bld={target}" not in str(body):
                    return
            headers = {}
            try:
                headers = dict(request.headers or {})
            except Exception:
                headers = {}
            self._captured_request = {
                "url": url,
                "method": request.method,
                "headers": headers,
                "body": body,
                "params": params or {},
                "ts": time.time() * 1000.0,
            }
            self._capture_active = False
        except Exception:
            return

    def _begin_context_capture(self, bld: str | None):
        self._captured_request = None
        self._capture_target = bld or ""
        self._capture_since = time.time()
        self._capture_active = True

    def _poll_context_capture(self, timeout_sec: float = 30.0):
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._captured_request is not None:
                self._capture_active = False
                return self._captured_request
            _maybe_sleep(0.2)
        self._capture_active = False
        return None

    def _install_capture_hooks(self):
        script = """
        () => {
            if (window.__krxCaptureInstalled) {
                return true;
            }
            window.__krxCaptureInstalled = true;
            window.__krxLastRequest = null;
            window.__krxLastResponse = null;
            window.__krxLastRequestTs = 0;
            window.__krxCaptureArmed = false;
            window.__krxCaptureClickTs = 0;
            const normalizeHeaders = (headers) => {
                const out = {};
                if (!headers) {
                    return out;
                }
                try {
                    if (headers instanceof Headers) {
                        headers.forEach((v, k) => {
                            out[k] = v;
                        });
                        return out;
                    }
                } catch (e) {}
                if (Array.isArray(headers)) {
                    for (const pair of headers) {
                        if (pair && pair.length >= 2) {
                            out[pair[0]] = pair[1];
                        }
                    }
                    return out;
                }
                if (typeof headers === "object") {
                    for (const [k, v] of Object.entries(headers)) {
                        out[k] = String(v);
                    }
                }
                return out;
            };
            const normalizeBody = (body) => {
                if (!body) {
                    return null;
                }
                try {
                    if (typeof body === "string") {
                        return body;
                    }
                    if (body instanceof URLSearchParams) {
                        return body.toString();
                    }
                    if (body instanceof FormData) {
                        const params = new URLSearchParams();
                        for (const [k, v] of body.entries()) {
                            params.append(k, String(v));
                        }
                        return params.toString();
                    }
                } catch (e) {}
                return null;
            };
            const toAbs = (url) => {
                try {
                    return new URL(url, document.location.href).href;
                } catch (e) {
                    return url;
                }
            };
            const matchesTarget = (body) => {
                const target = window.__krxCaptureBld;
                if (!target) {
                    return true;
                }
                if (!body) {
                    return false;
                }
                try {
                    const params = new URLSearchParams(body);
                    const got = params.get("bld");
                    return got === target;
                } catch (e) {
                    const needle = "bld=" + encodeURIComponent(target);
                    return String(body).includes(needle);
                }
            };
            const origFetch = window.fetch;
            window.fetch = async function(input, init = {}) {
                const shouldCapture = () => {
                    try {
                        const url = typeof input === "string" ? input : input.url;
                        const absUrl = toAbs(url);
                        const body = normalizeBody(init && init.body);
                        return (
                            absUrl &&
                            absUrl.includes("getJsonData") &&
                            window.__krxCaptureArmed &&
                            matchesTarget(body)
                        );
                    } catch (e) {
                        return false;
                    }
                };
                try {
                    const url = typeof input === "string" ? input : input.url;
                    const absUrl = toAbs(url);
                    const method = (init && init.method) || "GET";
                    const headers = normalizeHeaders(init && init.headers);
                    const body = normalizeBody(init && init.body);
                    if (
                        absUrl &&
                        absUrl.includes("getJsonData") &&
                        window.__krxCaptureArmed &&
                        matchesTarget(body)
                    ) {
                        window.__krxLastRequest = {
                            url: absUrl,
                            method,
                            headers,
                            body,
                            ts: Date.now(),
                        };
                        window.__krxLastRequestTs = Date.now();
                    }
                } catch (e) {}
                const resp = await origFetch.apply(this, arguments);
                if (shouldCapture()) {
                    try {
                        const clone = resp.clone();
                        clone.text().then((text) => {
                            window.__krxLastResponse = {
                                url: resp.url || "",
                                status: resp.status,
                                body: text || "",
                                ts: Date.now(),
                            };
                            window.__krxCaptureArmed = false;
                        });
                    } catch (e) {}
                }
                return resp;
            };
            const origOpen = XMLHttpRequest.prototype.open;
            const origSend = XMLHttpRequest.prototype.send;
            const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
            XMLHttpRequest.prototype.open = function(method, url) {
                this.__krxMethod = method;
                this.__krxUrl = toAbs(url);
                this.__krxHeaders = {};
                return origOpen.apply(this, arguments);
            };
            XMLHttpRequest.prototype.setRequestHeader = function(k, v) {
                this.__krxHeaders = this.__krxHeaders || {};
                this.__krxHeaders[k] = v;
                return origSetHeader.apply(this, arguments);
            };
            XMLHttpRequest.prototype.send = function(body) {
                try {
                    this.__krxBody = normalizeBody(body);
                    if (
                        this.__krxUrl &&
                        this.__krxUrl.includes("getJsonData") &&
                        window.__krxCaptureArmed &&
                        matchesTarget(this.__krxBody)
                    ) {
                        window.__krxLastRequest = {
                            url: this.__krxUrl,
                            method: this.__krxMethod || "POST",
                            headers: this.__krxHeaders || {},
                            body: this.__krxBody,
                            ts: Date.now(),
                        };
                        window.__krxLastRequestTs = Date.now();
                        this.__krxCapture = true;
                        const self = this;
                        const handler = () => {
                            if (self.readyState === 4 && self.__krxCapture) {
                                window.__krxLastResponse = {
                                    url: self.__krxUrl,
                                    status: self.status,
                                    body: self.responseText || "",
                                    ts: Date.now(),
                                };
                                window.__krxCaptureArmed = false;
                                try { self.removeEventListener("readystatechange", handler); } catch (e) {}
                            }
                        };
                        try { this.addEventListener("readystatechange", handler); } catch (e) {}
                    }
                } catch (e) {}
                return origSend.apply(this, arguments);
            };
            const isQueryBtn = (el) => {
                const text = (el.innerText || el.value || "").trim();
                return text.includes("조회");
            };
            document.addEventListener(
                "click",
                (evt) => {
                    const target = evt.target;
                    if (!target) {
                        return;
                    }
                    const btn = target.closest(
                        "button, input[type='button'], input[type='submit'], a"
                    );
                    if (btn && isQueryBtn(btn)) {
                        window.__krxCaptureArmed = true;
                        window.__krxCaptureClickTs = Date.now();
                    }
                },
                true
            );
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script)
                except PlaywrightError:
                    continue

    def _install_network_hooks(self):
        if self._net_hooks_installed:
            return
        def _on_response(resp):
            try:
                url = resp.url or ""
                req = resp.request
                method = (req.method or "").upper()
                if method not in ("POST", "GET"):
                    return
                try:
                    resource_type = req.resource_type or ""
                except Exception:
                    resource_type = ""
                try:
                    headers = req.headers or {}
                except Exception:
                    headers = {}
                referer = ""
                if isinstance(headers, dict):
                    referer = headers.get("referer") or headers.get("Referer") or ""
                try:
                    content_type = resp.headers.get("content-type", "")
                except Exception:
                    content_type = ""
                if self._net_capture_active and "data.krx.co.kr" in url:
                    if resource_type in ("xhr", "fetch") or "/comm/" in url:
                        item = {
                            "url": url,
                            "status": resp.status,
                            "content_type": content_type,
                            "referer": referer,
                            "resource_type": resource_type,
                            "ts": time.time() * 1000.0,
                        }
                        self._net_recent.append(item)
                        if len(self._net_recent) > 12:
                            self._net_recent = self._net_recent[-12:]
                if "getJsonData" not in url:
                    return
                try:
                    post_data = req.post_data or ""
                except Exception:
                    post_data = ""
                if isinstance(post_data, str) and len(post_data) > 1000:
                    post_data = post_data[:1000]
                self._net_last_seen = {
                    "url": url,
                    "status": resp.status,
                    "content_type": content_type,
                    "referer": referer,
                    "resource_type": resource_type,
                    "post_data": post_data,
                    "ts": time.time() * 1000.0,
                }
                self.net_debug = json.dumps(self._net_last_seen, ensure_ascii=True)
                if not self._net_capture_active:
                    return
                target = self._net_capture_target or ""
                if target:
                    bld = _extract_bld_from_body(post_data)
                    if not bld:
                        return
                    if bld != target:
                        return
                try:
                    body_text = resp.text()
                except Exception:
                    try:
                        raw = resp.body()
                        body_text = raw.decode("utf-8", "replace")
                    except Exception:
                        body_text = ""
                self._net_captured_response = {
                    "url": url,
                    "status": resp.status,
                    "body": body_text,
                    "ts": time.time() * 1000.0,
                    "content_type": content_type,
                    "referer": referer,
                    "resource_type": resource_type,
                    "post_data": post_data,
                }
                self._net_capture_active = False
            except Exception:
                return
        try:
            self.context.on("response", _on_response)
        except Exception:
            return
        self._net_hooks_installed = True

    def _begin_network_capture(self, bld: str | None):
        self._net_captured_response = None
        self._net_capture_target = bld or ""
        self._net_capture_menu_id = _bld_env_menu_id(bld or "")
        self._net_capture_since = time.time()
        self._net_recent = []
        self._net_capture_active = True

    def _poll_network_capture(self, timeout_sec: float = 30.0):
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._net_captured_response is not None:
                self._net_capture_active = False
                return self._net_captured_response
            _maybe_sleep(0.2)
        self._net_capture_active = False
        return None

    def _poll_captured_request(
        self, timeout_sec: float = 60.0, min_ts: float | None = None
    ) -> dict[str, object] | None:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            for page in list(self.context.pages):
                for frame in page.frames:
                    try:
                        data = frame.evaluate("() => window.__krxLastRequest || null")
                    except PlaywrightError:
                        continue
                    if isinstance(data, dict) and data.get("url"):
                        if min_ts is not None and data.get("ts"):
                            try:
                                if float(data.get("ts", 0)) < float(min_ts):
                                    continue
                            except Exception:
                                pass
                        return data
            _maybe_sleep(0.2)
        return None

    def _poll_captured_response(
        self, timeout_sec: float = 60.0, min_ts: float | None = None
    ) -> dict[str, object] | None:
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            for page in list(self.context.pages):
                for frame in page.frames:
                    try:
                        data = frame.evaluate("() => window.__krxLastResponse || null")
                    except PlaywrightError:
                        continue
                    if isinstance(data, dict) and data.get("body") is not None:
                        if min_ts is not None and data.get("ts"):
                            try:
                                if float(data.get("ts", 0)) < float(min_ts):
                                    continue
                            except Exception:
                                pass
                        return data
            _maybe_sleep(0.2)
        return None

    def _reset_capture_state(self):
        script = """
        () => {
            window.__krxLastRequest = null;
            window.__krxLastResponse = null;
            window.__krxLastRequestTs = 0;
            window.__krxCaptureArmed = false;
            window.__krxCaptureClickTs = 0;
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script)
                except PlaywrightError:
                    continue

    def _set_capture_target(self, bld: str):
        script = """
        (target) => {
            window.__krxCaptureBld = target;
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script, bld)
                except PlaywrightError:
                    continue

    def _arm_capture(self):
        script = """
        () => {
            window.__krxCaptureArmed = true;
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script)
                except PlaywrightError:
                    continue

    def _dump_mdi_state(self, bld: str) -> str:
        script = """
        (args) => {
            const labels = (args && args.labels) || [];
            const prefix = (args && args.prefix) || "";
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const wanted = labels.map((l) => norm(l));
            const tabs = [];
            const hits = [];
            const nodes = Array.from(document.querySelectorAll("li, a, div, span"));
            for (const node of nodes) {
                const text = (node.innerText || "").trim();
                if (!text) continue;
                const data = node.dataset || {};
                const menuid = data.menuid || data.menuId || "";
                const cls = (node.className || "").toString();
                const isTabLike = /tab|mdi/i.test(cls) || text.startsWith("[");
                if (isTabLike && tabs.length < 30) {
                    tabs.push({ text, menuid, cls });
                }
                const textNorm = norm(text);
                if (wanted.some((w) => textNorm.includes(w))) {
                    const href = node.href || "";
                    const onclick = node.getAttribute ? node.getAttribute("onclick") : "";
                    if (hits.length < 10) {
                        hits.push({ text, menuid, href, onclick, cls });
                    }
                }
            }
            let active = "";
            let activeMenuId = "";
            const activeNodes = Array.from(
                document.querySelectorAll("[role='tab'][aria-selected='true'], li.on, li.active, .tab-on")
            );
            for (const node of activeNodes) {
                const text = (node.innerText || "").trim();
                if (text) {
                    active = text;
                    const data = node.dataset || {};
                    activeMenuId = data.menuid || data.menuId || "";
                    break;
                }
            }
            let menuIdFromUrl = "";
            try {
                const m = String(document.location.href || "").match(/menuId=([A-Z0-9]+)/);
                if (m) menuIdFromUrl = m[1];
            } catch (e) {}
            let mdiViewId = "";
            let mdiModuleName = "";
            let mdcReady = false;
            try {
                mdcReady = Boolean(window.mdc);
                if (window.mdc && typeof mdc.getMdiView === "function") {
                    const view = mdc.getMdiView();
                    if (view && view.id) mdiViewId = String(view.id);
                }
                if (window.mdc && mdc.module && typeof mdc.module.getMdiModuleName === "function") {
                    mdiModuleName = String(mdc.module.getMdiModuleName() || "");
                }
            } catch (e) {}
            const searchBtn = Boolean(document.querySelector("#jsSearchButton"));
            const forms = Array.from(document.querySelectorAll("form")).slice(0, 6).map((f) => {
                return {
                    id: f.id || "",
                    name: f.name || "",
                    action: f.getAttribute("action") || "",
                };
            });
            let targetForm = null;
            if (prefix) {
                try {
                    const sel = `form[id^="${prefix}"], form[name^="${prefix}"]`;
                    const tf = document.querySelector(sel);
                    if (tf) {
                        targetForm = {
                            id: tf.id || "",
                            name: tf.name || "",
                            action: tf.getAttribute("action") || "",
                        };
                    }
                } catch (e) {}
            }
            let lastRequest = null;
            let lastResponse = null;
            try {
                if (window.__krxLastRequest) {
                    lastRequest = {
                        url: window.__krxLastRequest.url || "",
                        method: window.__krxLastRequest.method || "",
                        ts: window.__krxLastRequest.ts || 0,
                    };
                }
                if (window.__krxLastResponse) {
                    const body = window.__krxLastResponse.body || "";
                    lastResponse = {
                        url: window.__krxLastResponse.url || "",
                        status: window.__krxLastResponse.status || 0,
                        ts: window.__krxLastResponse.ts || 0,
                        bodyHead: String(body).slice(0, 120),
                    };
                }
            } catch (e) {}
            return {
                url: document.location.href,
                title: document.title || "",
                active,
                activeMenuId,
                menuIdFromUrl,
                mdiViewId,
                mdiModuleName,
                mdcReady,
                searchBtn,
                forms,
                targetForm,
                lastRequest,
                lastResponse,
                tabs,
                hits,
            };
        }
        """
        labels = _bld_tab_labels(bld)
        prefix = _bld_form_prefix(bld)
        fallback = ""
        for page in list(self.context.pages):
            page_url = ""
            try:
                page_url = page.url or ""
            except Exception:
                page_url = ""
            for frame in page.frames:
                try:
                    data = frame.evaluate(script, {"labels": labels, "prefix": prefix})
                except PlaywrightError:
                    continue
                if not isinstance(data, dict) or not data.get("tabs"):
                    continue
                payload = json.dumps(data, ensure_ascii=True)
                if "data.krx.co.kr" in page_url or "data.krx.co.kr" in str(data.get("url", "")):
                    return payload
                if not fallback:
                    fallback = payload
        return ""

    def _dump_active_page(self) -> str:
        page = self._pick_active_page() or self.page
        try:
            active_url = page.url or ""
        except Exception:
            active_url = ""
        try:
            active_title = page.title() or ""
        except Exception:
            active_title = ""
        pages = []
        for item in list(self.context.pages)[-8:]:
            try:
                url = item.url or ""
            except Exception:
                url = ""
            try:
                title = item.title() or ""
            except Exception:
                title = ""
            pages.append({"url": url, "title": title})
        return json.dumps(
            {"activeUrl": active_url, "activeTitle": active_title, "pages": pages},
            ensure_ascii=True,
        )

    def _activate_tab_by_labels(self, labels: list[str]) -> bool:
        if not labels:
            return False
        script = """
        (labels) => {
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const wanted = labels.map((l) => norm(l));
            const nodes = Array.from(document.querySelectorAll("li, a, span, div"));
            const matches = nodes.filter((el) => {
                const text = norm(el.innerText || "");
                if (!text) return false;
                return wanted.some((w) => text.includes(w));
            });
            if (!matches.length) return false;
            let target = matches[0];
            const tab = target.closest("li") || target.closest("div") || target;
            try { tab.scrollIntoView({block: "center"}); } catch (e) {}
            try { tab.click(); } catch (e) {}
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    if frame.evaluate(script, labels):
                        return True
                except PlaywrightError:
                    continue
        return False

    def _find_menu_id_by_labels(self, labels: list[str]) -> str:
        if not labels:
            return ""
        script = """
        (labels) => {
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const wanted = labels.map((l) => norm(l));
            const nodes = Array.from(document.querySelectorAll("a, button, li, span, div"));
            for (const node of nodes) {
                const text = norm(node.innerText || "");
                if (!text) continue;
                if (!wanted.some((w) => text.includes(w))) continue;
                const data = node.dataset || {};
                const menuid = data.menuid || data.menuId || "";
                if (menuid) return menuid;
                const href = node.href || "";
                let m = href.match(/menuId=([A-Z0-9]+)/);
                if (m) return m[1];
                const onclick = node.getAttribute && node.getAttribute("onclick");
                if (onclick) {
                    m = onclick.match(/menuId=([A-Z0-9]+)/);
                    if (m) return m[1];
                    m = onclick.match(/(MDC\\d{9,})/);
                    if (m) return m[1];
                }
            }
            return "";
        }
        """
        for page in list(self.context.pages):
            if "data.krx.co.kr" not in (page.url or ""):
                continue
            for frame in page.frames:
                try:
                    menu_id = frame.evaluate(script, labels)
                except PlaywrightError:
                    continue
                if isinstance(menu_id, str) and menu_id.strip():
                    return menu_id.strip()
        return ""

    def _open_menu_by_id(self, menu_id: str) -> bool:
        if not menu_id:
            return False
        # Prefer in-app menu open to avoid MDI restoring unrelated tabs.
        if self._open_menu_by_id_dom(menu_id):
            return True
        if os.environ.get("KRX_FORCE_GOTO", "0").strip() != "1":
            return False
        url = f"https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId={menu_id}"
        ok = self._safe_goto(
            url,
            wait_until="domcontentloaded",
            referer="https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd",
        )
        try:
            _maybe_wait(self.page, 1200)
        except Exception:
            pass
        return ok

    def _open_menu_by_id_dom(self, menu_id: str) -> bool:
        script = """
        (menuId) => {
            const tryGlobal = () => {
                const cands = [
                    "goMenu",
                    "fnGoMenu",
                    "fnMoveMenu",
                    "fnMenu",
                    "openMenu",
                    "openMdi",
                    "menuLink",
                ];
                for (const name of cands) {
                    const fn = window[name];
                    if (typeof fn === "function") {
                        try { fn(menuId); return true; } catch (e) {}
                    }
                }
                try {
                    if (window.mdc && mdc.menu) {
                        const m = mdc.menu;
                        const mCands = ["openMenu", "openMdi", "openMenuById", "menuOpen", "clickMenu"];
                        for (const name of mCands) {
                            const fn = m[name];
                            if (typeof fn === "function") {
                                try { fn(menuId); return true; } catch (e) {}
                            }
                        }
                    }
                } catch (e) {}
                return false;
            };
            if (tryGlobal()) return true;
            const node =
                document.querySelector(`[data-menuid='${menuId}']`) ||
                document.querySelector(`[data-menuId='${menuId}']`);
            if (node) {
                try { node.scrollIntoView({block: "center"}); } catch (e) {}
                try { node.click(); return true; } catch (e) {}
            }
            const nodes = Array.from(document.querySelectorAll("a, button, li, span, div"));
            for (const n of nodes) {
                const onclick = n.getAttribute && n.getAttribute("onclick");
                if (onclick && onclick.includes(menuId)) {
                    try { n.scrollIntoView({block: "center"}); } catch (e) {}
                    try { n.click(); return true; } catch (e) {}
                }
            }
            return false;
        }
        """
        for page in list(self.context.pages):
            if "data.krx.co.kr" not in (page.url or ""):
                continue
            for frame in page.frames:
                try:
                    ok = frame.evaluate(script, menu_id)
                except PlaywrightError:
                    continue
                if ok:
                    try:
                        _maybe_wait(self.page, 1200)
                    except Exception:
                        pass
                    return True
        return False

    def _reset_mdi_state(self) -> None:
        if self._mdi_reset_done:
            return
        if os.environ.get("KRX_RESET_MDI", "1").strip() != "1":
            return
        script = """
        () => {
            const removed = [];
            const patterns = ["mdi", "menu", "tab", "mdc"];
            try {
                const keys = [];
                for (let i = 0; i < localStorage.length; i++) {
                    keys.push(localStorage.key(i));
                }
                for (const k of keys) {
                    let val = "";
                    try { val = localStorage.getItem(k) || ""; } catch (e) {}
                    const hay = (k + ":" + val).toLowerCase();
                    if (patterns.some((p) => hay.includes(p))) {
                        try { localStorage.removeItem(k); removed.push(k); } catch (e) {}
                    }
                }
            } catch (e) {}
            try { sessionStorage.clear(); } catch (e) {}
            return removed;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script)
                except PlaywrightError:
                    continue
        self._mdi_reset_done = True

    def _wait_for_menu_view(self, menu_id: str, timeout_sec: float = 6.0) -> bool:
        if not menu_id:
            return True
        script = """
        () => {
            try {
                if (window.mdc && typeof mdc.getMdiView === "function") {
                    const view = mdc.getMdiView();
                    if (view && view.id) {
                        return String(view.id);
                    }
                }
            } catch (e) {}
            return "";
        }
        """
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            for page in list(self.context.pages):
                for frame in page.frames:
                    try:
                        view_id = frame.evaluate(script)
                    except PlaywrightError:
                        continue
                    if isinstance(view_id, str) and view_id.strip() == menu_id:
                        return True
            _maybe_sleep(0.2)
        return False

    def _menu_matches_bld(self, bld: str) -> bool:
        _, tail = _parse_bld_path(bld)
        prefix = _bld_form_prefix(bld)
        module_name = _bld_module_name(bld)
        for page in list(self.context.pages):
            for frame in page.frames:
                if not self._frame_has_data_form(frame):
                    continue
                try:
                    url = frame.url or ""
                except Exception:
                    url = ""
                if tail and tail in url:
                    return True
                if prefix:
                    try:
                        has_form = frame.evaluate(
                            """
                            (pref) => {
                                const sel = `form[id^='${pref}'], form[name^='${pref}']`;
                                return Boolean(document.querySelector(sel));
                            }
                            """,
                            prefix,
                        )
                    except PlaywrightError:
                        has_form = False
                    if has_form:
                        return True
                if module_name:
                    try:
                        mod_ok = frame.evaluate(
                            """
                            (modName) => {
                                try {
                                    if (window.mdc && mdc.module && typeof mdc.module.getModule === "function") {
                                        const mod = mdc.module.getModule(modName);
                                        return Boolean(mod && typeof mod.getList === "function");
                                    }
                                } catch (e) {}
                                return false;
                            }
                            """,
                            module_name,
                        )
                    except PlaywrightError:
                        mod_ok = False
                    if mod_ok:
                        return True
        allow_text = os.environ.get("KRX_MENU_MATCH_TEXT", "0").strip() == "1"
        if not allow_text:
            return False
        keywords = _bld_keywords(bld)
        if not keywords:
            return False
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    text = frame.evaluate(
                        """
                        () => {
                            const title = document.title || "";
                            const bodyText = (document.body && document.body.innerText) || "";
                            return (title + " " + bodyText).slice(0, 4000);
                        }
                        """
                    )
                except PlaywrightError:
                    continue
                if any(k in text for k in keywords):
                    return True
        return False

    def _frame_has_data_form(self, frame) -> bool:
        try:
            return bool(
                frame.evaluate(
                    """
                    () => {
                        const form = document.querySelector("form[action*='getJsonData']");
                        const bld = document.querySelector("input[name='bld'], input#bld");
                        const date = document.querySelector(
                            "input[name='trdDd'], input#trdDd, input[name='strtDd']"
                        );
                        const searchBtn = document.querySelector(
                            "#jsSearchButton, a#jsSearchButton, .btn_component_search[name='search'], a[name='search']"
                        );
                        const query = Array.from(
                            document.querySelectorAll(
                                "button, input[type='button'], input[type='submit'], a"
                            )
                        ).some((el) => {
                            const text = (el.innerText || el.value || "").trim();
                            return text.includes("조회");
                        });
                        return Boolean(form || (bld && date) || (date && query) || searchBtn);
                    }
                    """
                )
            )
        except PlaywrightError:
            return False

    def _open_menu_by_search(self, query: str) -> bool:
        if os.environ.get("KRX_ALLOW_MENU_SEARCH", "0").strip() != "1":
            return False
        if not query:
            return False
        script = """
        (query) => {
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const inputs = Array.from(document.querySelectorAll("input[type='text'], input"));
            const target = inputs.find((el) => {
                const ph = norm(el.placeholder || "");
                return ph.includes("화면번호") || ph.includes("화면명") || ph.includes("검색");
            }) || inputs[0];
            if (!target) return false;
            target.focus();
            target.value = query;
            target.dispatchEvent(new Event("input", { bubbles: true }));
            target.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", keyCode: 13, which: 13, bubbles: true }));
            target.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", keyCode: 13, which: 13, bubbles: true }));
            const btn = document.querySelector("button, a");
            if (btn) {
                try { btn.click(); } catch (e) {}
            }
            return true;
        }
        """
        page = self.page
        if "data.krx.co.kr" not in (page.url or ""):
            return False
        for frame in page.frames:
            try:
                ok = frame.evaluate(script, query)
            except PlaywrightError:
                continue
            if ok:
                    try:
                        _maybe_wait(self.page, 1200)
                    except Exception:
                        pass
                    return True
        return False

    def _block_menu_ids(self):
        raw = os.environ.get("KRX_BLOCK_MENU_IDS", "MDC0201080101")
        ids = [val.strip() for val in raw.split(",") if val.strip()]
        if not ids:
            return
        script = """
        (ids) => {
            const norm = (s) => (s || "").toUpperCase();
            const blocked = ids.map(norm);
            if (!blocked.length) return false;
            const shouldBlock = (id) => {
                const val = norm(id);
                return blocked.some((b) => val.includes(b));
            };
            const wrap = (name) => {
                const fn = window[name];
                if (typeof fn !== "function") return;
                if (fn.__krxWrapped) return;
                window[name] = function(...args) {
                    const id = args && args.length ? String(args[0]) : "";
                    if (shouldBlock(id)) {
                        return false;
                    }
                    return fn.apply(this, args);
                };
                window[name].__krxWrapped = true;
            };
            ["goMenu","fnGoMenu","fnMoveMenu","fnMenu","openMenu","openMdi","menuLink"].forEach(wrap);
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script, ids)
                except PlaywrightError:
                    continue

    def _install_tab_closer(self):
        if os.environ.get("KRX_CLOSE_TABS", "0").strip() != "2":
            return
        keywords = os.environ.get(
            "KRX_CLOSE_TAB_KEYWORDS",
            "오늘 청약,청약·매매 가능 상품,청약매매 가능 상품,18001",
        )
        labels = [k.strip() for k in keywords.split(",") if k.strip()]
        if not labels:
            return
        script = """
        (labels) => {
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const wanted = labels.map((l) => norm(l));
            if (window.__krxTabCloser) return true;
            window.__krxTabCloser = setInterval(() => {
                const nodes = Array.from(document.querySelectorAll("li, a, span, div"));
                for (const node of nodes) {
                    const text = norm(node.innerText || "");
                    if (!text) continue;
                    if (!wanted.some((w) => text.includes(w))) continue;
                    const tab = node.closest("li") || node.closest("div");
                    if (!tab) continue;
                    const closeBtn = tab.querySelector(
                        "button[title*='닫기'], a[title*='닫기'], .btn_close, .btnClose, .close, .tab_close"
                    );
                    if (closeBtn) {
                        try { closeBtn.click(); } catch (e) {}
                    }
                }
            }, 800);
            return true;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script, labels)
                except PlaywrightError:
                    continue

    def _close_unwanted_tabs(self):
        if os.environ.get("KRX_CLOSE_TABS", "0").strip() == "0":
            return
        keywords = os.environ.get(
            "KRX_CLOSE_TAB_KEYWORDS",
            "오늘 청약,청약·매매 가능 상품,청약매매 가능 상품",
        )
        labels = [k.strip() for k in keywords.split(",") if k.strip()]
        if not labels:
            return
        script = """
        (labels) => {
            const norm = (s) => (s || "").replace(/\\s+/g, "");
            const wanted = labels.map((l) => norm(l));
            const nodes = Array.from(document.querySelectorAll("li, a, span, div"));
            let closed = 0;
            for (const node of nodes) {
                const text = norm(node.innerText || "");
                if (!text) continue;
                if (!wanted.some((w) => text.includes(w))) continue;
                const tab = node.closest("li") || node.closest("div");
                if (!tab) continue;
                const closeBtn = tab.querySelector(
                    "button[title*='닫기'], a[title*='닫기'], .btn_close, .btnClose, .close, .tab_close"
                );
                if (closeBtn) {
                    try { closeBtn.click(); closed += 1; } catch (e) {}
                }
            }
            return closed;
        }
        """
        for page in list(self.context.pages):
            for frame in page.frames:
                try:
                    frame.evaluate(script, labels)
                except PlaywrightError:
                    continue

    def _extract_form_template(self, frame, bld: str) -> dict[str, object] | None:
        _, tail = _parse_bld_path(bld)
        try:
            forms = frame.evaluate(
                """
                (targetTail) => {
                    const results = [];
                    const forms = Array.from(document.querySelectorAll("form"));
                    for (const form of forms) {
                        const action = form.getAttribute("action") || "";
                        if (!action.includes("getJsonData")) {
                            continue;
                        }
                        const payload = {};
                        const nodes = form.querySelectorAll("input, select, textarea");
                        for (const node of nodes) {
                            const name = node.name || node.id;
                            if (!name) continue;
                            let value = "";
                            if (node.tagName === "SELECT") {
                                value = node.value || "";
                            } else if (node.type === "checkbox" || node.type === "radio") {
                                if (!node.checked) continue;
                                value = node.value || "on";
                            } else {
                                value = node.value || "";
                            }
                            payload[name] = value;
                        }
                        let absUrl = action;
                        try {
                            absUrl = new URL(action, document.location.href).href;
                        } catch (e) {}
                        results.push({ action: absUrl, payload });
                    }
                    return results;
                }
                """,
                tail,
            )
        except PlaywrightError:
            return None
        if not isinstance(forms, list) or not forms:
            return None
        match = None
        fallback = None
        for item in forms:
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("bld") and tail in str(payload.get("bld")):
                match = item
                break
            if not fallback:
                fallback = item
        chosen = match or fallback
        if not chosen:
            return None
        referer = ""
        try:
            referer = frame.url
        except Exception:
            referer = self.page.url
        return {
            "url": chosen.get("action"),
            "payload": chosen.get("payload") or {},
            "headers": {},
            "referer": referer,
            "captured_bld": chosen.get("payload", {}).get("bld", ""),
        }

    def _select_existing_page(self):
        pages = list(self.context.pages)
        if not pages:
            return self.context.new_page()
        for page in reversed(pages):
            if "data.krx.co.kr" in (page.url or "") and not _is_blocked_menu_url(page.url or ""):
                return page
        return pages[-1]

    def _safe_goto(
        self, url: str, wait_until: str = "domcontentloaded", referer: str | None = None
    ) -> bool:
        try:
            self.page.goto(url, wait_until=wait_until, referer=referer)
            return True
        except PlaywrightError:
            return False

    def _ensure_krx_page(self):
        current_url = self.page.url or ""
        if "data.krx.co.kr" in current_url:
            return
        candidate = self._select_existing_page()
        if candidate and "data.krx.co.kr" in (candidate.url or ""):
            self.page = candidate
            return
        self._safe_goto(self.referrer, wait_until="domcontentloaded", referer=self.referrer)
        try:
            _maybe_wait(self.page, 1200)
        except Exception:
            pass

    def _ensure_login(self):
        self._safe_goto(
            "https://data.krx.co.kr/contents/MDC/MAIN/main/index.cmd",
            wait_until="domcontentloaded",
        )
        _maybe_wait(self.page, 1500)
        self._safe_goto(self.referrer, wait_until="domcontentloaded")
        _maybe_wait(self.page, 1500)
        _maybe_wait(self.page, 1500)
        self._safe_goto(self.referrer, wait_until="domcontentloaded")
        _maybe_wait(self.page, 1500)

    def _select_data_frame(self, bld: str | None = None):
        frames = list(self.page.frames)
        if bld:
            _, tail = _parse_bld_path(bld)
            for frame in frames:
                url = frame.url or ""
                if tail in url and self._frame_has_data_form(frame):
                    return frame
            for frame in frames:
                try:
                    has_form = frame.evaluate(
                        """
                        () => {
                            const hasDate =
                                document.querySelector("input[name='trdDd'], input#trdDd");
                            const hasBld =
                                document.querySelector("input[name='bld'], input#bld");
                            return Boolean(hasDate || hasBld);
                        }
                        """
                    )
                except PlaywrightError:
                    continue
                if has_form and self._frame_has_data_form(frame):
                    return frame
        for frame in frames:
            if self._frame_has_data_form(frame):
                return frame
        for frame in frames:
            url = frame.url or ""
            if "mdiLoader" in url or "/contents/MDC/MDI/" in url:
                return frame
        return self.page.main_frame

    def _find_frame_for_bld(self, bld: str):
        _, tail = _parse_bld_path(bld)
        prefix = _bld_form_prefix(bld)
        pages = list(self.context.pages)
        for page in reversed(pages):
            if _is_blocked_menu_url(page.url or ""):
                continue
            for frame in page.frames:
                try:
                    url = frame.url or ""
                except Exception:
                    url = ""
                if tail and tail in url and self._frame_has_data_form(frame):
                    return page, frame
                try:
                    has_target = frame.evaluate(
                        """
                        (data) => {
                            const target = data.target || "";
                            const pref = data.pref || "";
                            if (pref) {
                                const sel = `form[id^='${pref}'], form[name^='${pref}']`;
                                const prefForm = document.querySelector(sel);
                                if (prefForm) return true;
                            }
                            const form = document.querySelector("form[action]");
                            if (!form || !form.getAttribute("action")) {
                                return false;
                            }
                            const action = form.getAttribute("action") || "";
                            if (!action.includes("getJsonData")) {
                                return false;
                            }
                            const bldInput = document.querySelector("input[name='bld'], input#bld");
                            if (bldInput && bldInput.value && bldInput.value.includes(target)) {
                                return true;
                            }
                            return action.includes(target);
                        }
                        """,
                        {"target": tail, "pref": prefix},
                    )
                except PlaywrightError:
                    has_target = False
                if has_target and self._frame_has_data_form(frame):
                    return page, frame
        keywords = _bld_keywords(bld)
        if keywords:
            for page in reversed(pages):
                if _is_blocked_menu_url(page.url or ""):
                    continue
                for frame in page.frames:
                    if not self._frame_has_data_form(frame):
                        continue
                    try:
                        text = frame.evaluate(
                            """
                            () => {
                                const title = document.title || "";
                                const bodyText = (document.body && document.body.innerText) || "";
                                return (title + " " + bodyText).slice(0, 4000);
                            }
                            """
                        )
                    except PlaywrightError:
                        continue
                    if any(k in text for k in keywords):
                        return page, frame
        return None, None

    def _ensure_menu(self, bld: str) -> bool:
        # Fast path: if the correct frame is already loaded, do not touch MDI state.
        page, frame = self._find_frame_for_bld(bld)
        if page and frame:
            self.page = page
            self.data_frame = frame
            return True
        self._reset_mdi_state()
        self._block_menu_ids()
        self._install_tab_closer()
        self._close_unwanted_tabs()
        page, frame = self._find_frame_for_bld(bld)
        if page and frame:
            self.page = page
            self.data_frame = frame
            return True
        env_menu = _bld_env_menu_id(bld)
        if env_menu:
            if self._open_menu_by_id(env_menu):
                if not self._wait_for_menu_view(env_menu):
                    self.last_capture_error = "menu_view_mismatch"
                    return False
                if not self._menu_matches_bld(bld):
                    self.last_capture_error = "menu_open_mismatch"
                    return False
                page, frame = self._find_frame_for_bld(bld)
                if page and frame:
                    self.page = page
                    self.data_frame = frame
                    return True
            self.last_capture_error = "menu_open_failed"
            return False
        labels = _bld_tab_labels(bld)
        if labels:
            for label in labels:
                if self._open_menu_by_search(label):
                    if self._menu_matches_bld(bld):
                        page, frame = self._find_frame_for_bld(bld)
                        if page and frame:
                            self.page = page
                            self.data_frame = frame
                            return True
        use_tabs = os.environ.get("KRX_USE_TAB_ACTIVATE", "0").strip() == "1"
        if use_tabs and labels and self._activate_tab_by_labels(labels):
            try:
                _maybe_wait(self.page, 700)
            except Exception:
                pass
            page, frame = self._find_frame_for_bld(bld)
            if page and frame:
                self.page = page
                self.data_frame = frame
                return True
        labels = _bld_keywords(bld)
        menu_id = self._find_menu_id_by_labels(labels)
        if menu_id and self._open_menu_by_id(menu_id):
            if not self._menu_matches_bld(bld):
                self.last_capture_error = "menu_open_mismatch"
                return False
            page, frame = self._find_frame_for_bld(bld)
            if page and frame:
                self.page = page
                self.data_frame = frame
                return True
        auto_nav = os.environ.get("KRX_AUTO_NAV", "0").strip() == "1"
        if not auto_nav:
            self.last_capture_error = "screen_not_found"
            return False
        menu_url = _make_referer(bld)
        current_url = self.page.url or ""
        if menu_url not in current_url:
            self._safe_goto(menu_url, wait_until="domcontentloaded", referer=self.referrer)
            try:
                _maybe_wait(self.page, 1200)
            except Exception:
                pass
        self.data_frame = self._select_data_frame(bld)
        return self.data_frame is not None

    def _set_form_values(self, frame, date_str: str, extra_params: dict | None):
        params = extra_params or {}
        try:
            frame.evaluate(
                """
                (opts) => {
                    const dateInput = document.querySelector(
                        "input[name='trdDd'], input#trdDd, input[name='trdDd1'], input[name='strtDd']"
                    );
                    if (dateInput) {
                        dateInput.value = opts.date;
                    }
                    const endInput = document.querySelector("input[name='endDd']");
                    if (endInput) {
                        endInput.value = opts.date;
                    }
                    const marketSelect = document.querySelector(
                        "select[name='mktId'], select#mktId"
                    );
                    if (marketSelect) {
                        marketSelect.value = opts.mktId || "ALL";
                    }
                }
                """,
                {
                    "date": date_str,
                    "mktId": params.get("mktId", "ALL"),
                },
            )
        except PlaywrightError:
            pass

    def _trigger_query(self, frame) -> bool:
        try:
            return bool(
                frame.evaluate(
                    """
                    () => {
                        const direct = document.querySelector(
                            "#jsSearchButton, a#jsSearchButton, .btn_component_search[name='search'], a[name='search']"
                        );
                        if (direct) {
                            direct.click();
                            return true;
                        }
                        const tryModule = () => {
                            try {
                                const form = document.querySelector("form[id], form[name]");
                                const id = form ? (form.id || form.name || "") : "";
                                if (!id) return false;
                                const pref = id.split("_")[0];
                                if (!pref || !window.mdc || !mdc.module || typeof mdc.module.getModule !== "function") {
                                    return false;
                                }
                                const modName = pref + "_0";
                                const mod = mdc.module.getModule(modName);
                                if (!mod || typeof mod.getList !== "function") {
                                    return false;
                                }
                                const el = window.jQuery ? jQuery("#jsSearchButton") : null;
                                mod.getList(el);
                                return true;
                            } catch (e) {
                                return false;
                            }
                        };
                        if (tryModule()) {
                            return true;
                        }
                        const items = Array.from(
                            document.querySelectorAll(
                                "button, input[type='button'], input[type='submit'], a"
                            )
                        );
                        const btn = items.find((el) => {
                            const text = (el.innerText || el.value || "").trim();
                            return text.includes("조회");
                        });
                        if (btn) {
                            btn.click();
                            return true;
                        }
                        if (typeof window.fnSearch === "function") {
                            window.fnSearch();
                            return true;
                        }
                        if (typeof window.fnInquiry === "function") {
                            window.fnInquiry();
                            return true;
                        }
                        const form = document.querySelector("form");
                        if (form) {
                            form.submit();
                            return true;
                        }
                        return false;
                    }
                    """
                )
            )
        except PlaywrightError:
            return False

    def _trigger_query_any(self) -> bool:
        for page in reversed(self.context.pages):
            for frame in page.frames:
                if self._trigger_query(frame):
                    return True
        return False

    def _save_template_snapshot(self):
        if not self.template_dir:
            return
        try:
            self.template_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            return
        path = self.template_dir / "krx_templates.json"
        try:
            with path.open("w", encoding="utf-8") as handle:
                json.dump(self._req_templates, handle, ensure_ascii=True, indent=2)
        except Exception:
            return

    def _capture_request_template(
        self, bld: str, date_str: str, extra_params: dict | None, force: bool = False
    ) -> dict[str, object] | None:
        self.last_capture_error = ""
        self.capture_debug = ""
        self._ensure_krx_page()
        if "data.krx.co.kr" not in (self.page.url or ""):
            self.last_capture_error = "active_page_not_krx"
            self.capture_debug = self._dump_active_page()
            return None
        if not force:
            cached = self._req_templates.get(bld)
            if cached:
                return cached
        if not self.login_ok:
            self.last_capture_error = "login_failed"
            return None
        if not self._ensure_menu(bld):
            if not self.last_capture_error:
                self.last_capture_error = "screen_not_found"
            self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
            return None
        target_frame = self.data_frame or self.page.main_frame
        self._set_form_values(target_frame, date_str, extra_params)
        self._install_capture_hooks()
        self._reset_capture_state()
        self._set_capture_target(bld)
        self._arm_capture()
        self._begin_context_capture(bld)
        if not self._trigger_query(target_frame):
            allow_any = os.environ.get("KRX_ALLOW_ANY_TRIGGER", "0").strip() == "1"
            if allow_any:
                if not self._trigger_query_any():
                    self.last_capture_error = "trigger_failed"
                    self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
                    return None
            else:
                self.last_capture_error = "trigger_failed"
                self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
                return None
        data = self._poll_context_capture(timeout_sec=30.0)
        if not data:
            min_ts = self._capture_since * 1000.0
            data = self._poll_captured_request(timeout_sec=30.0, min_ts=min_ts)
        if not data:
            template = self._extract_form_template(target_frame, bld)
            if template:
                self._req_templates[bld] = template
                self._save_template_snapshot()
                return template
            self.last_capture_error = "capture_timeout"
            self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
            return None
        post_data = data.get("body") or ""
        payload = dict(parse_qsl(post_data, keep_blank_values=True))
        captured_bld = payload.get("bld") or ""
        headers = {}
        for key, val in (data.get("headers") or {}).items():
            if str(key).lower() in {
                "accept",
                "content-type",
                "origin",
                "referer",
                "user-agent",
                "x-requested-with",
            }:
                headers[str(key)] = str(val)
        payload["bld"] = bld
        referer = ""
        if isinstance(headers, dict):
            referer = headers.get("Referer") or headers.get("referer") or ""
        if not referer:
            try:
                referer = target_frame.url or self.page.url
            except Exception:
                referer = self.page.url
        template = {
            "url": data.get("url"),
            "payload": payload,
            "headers": headers,
            "referer": referer,
            "captured_bld": captured_bld,
        }
        self._req_templates[bld] = template
        self._save_template_snapshot()
        return template

    def _capture_page_response(
        self, bld: str, date_str: str, extra_params: dict | None
    ) -> dict[str, object] | None:
        self.last_capture_error = ""
        self.capture_debug = ""
        self._log_stage(date_str, "capture_stage", f"{bld}: start page={self.page.url}")
        self._ensure_krx_page()
        self._log_stage(date_str, "capture_stage", f"{bld}: ensure_krx_page url={self.page.url}")
        if "data.krx.co.kr" not in (self.page.url or ""):
            self.last_capture_error = "active_page_not_krx"
            self.capture_debug = self._dump_active_page()
            return None
        if not self.login_ok:
            self.last_capture_error = "login_failed"
            return None
        if not self._ensure_menu(bld):
            if not self.last_capture_error:
                self.last_capture_error = "screen_not_found"
            self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
            if not self.net_debug and self._net_recent:
                self.net_debug = json.dumps(self._net_recent, ensure_ascii=True)
            skip_menu = os.environ.get("KRX_SKIP_MENU_CHECK", "1").strip() == "1"
            if not skip_menu:
                return None
        self._log_stage(
            date_str,
            "capture_stage",
            f"{bld}: ensure_menu ok page={self.page.url} frame={getattr(self.data_frame,'url','')}",
        )
        if not self._wait_for_module_ready(bld):
            self.last_capture_error = "module_not_ready"
            self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
            if not self.net_debug and self._net_recent:
                self.net_debug = json.dumps(self._net_recent, ensure_ascii=True)
            skip_ready = os.environ.get("KRX_SKIP_MODULE_CHECK", "1").strip() == "1"
            if not skip_ready:
                return None
        self._log_stage(date_str, "capture_stage", f"{bld}: module_ready ok")
        target_frame = self.data_frame or self.page.main_frame
        self._set_form_values(target_frame, date_str, extra_params)
        self._log_stage(date_str, "capture_stage", f"{bld}: form_values set date={date_str}")
        self._install_capture_hooks()
        self._install_network_hooks()
        self._reset_capture_state()
        self._set_capture_target(bld)
        self._begin_context_capture(bld)
        self._arm_capture()
        self._begin_network_capture(bld)
        if not self._trigger_query(target_frame):
            allow_any = os.environ.get("KRX_ALLOW_ANY_TRIGGER", "0").strip() == "1"
            if allow_any:
                if not self._trigger_query_any():
                    self.last_capture_error = "trigger_failed"
                    self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
                    if not self.net_debug and self._net_recent:
                        self.net_debug = json.dumps(self._net_recent, ensure_ascii=True)
                    return None
            else:
                self.last_capture_error = "trigger_failed"
                self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
                if not self.net_debug and self._net_recent:
                    self.net_debug = json.dumps(self._net_recent, ensure_ascii=True)
                return None
        self._log_stage(date_str, "capture_stage", f"{bld}: trigger_sent")
        min_ts = self._capture_since * 1000.0
        self._log_stage(date_str, "capture_stage", f"{bld}: wait_response")
        data = self._poll_network_capture(timeout_sec=30.0)
        if not data:
            data = self._poll_captured_response(timeout_sec=30.0, min_ts=min_ts)
        if not data:
            self.last_capture_error = "response_timeout"
            self.capture_debug = self._dump_mdi_state(bld) or self._dump_active_page()
            if not self.net_debug and self._net_recent:
                self.net_debug = json.dumps(self._net_recent, ensure_ascii=True)
            return None
        self._log_stage(date_str, "capture_stage", f"{bld}: response_ok")
        return data

    def _wait_for_module_ready(self, bld: str, timeout_sec: float = 12.0) -> bool:
        prefix = _bld_form_prefix(bld)
        module_name = _bld_module_name(bld)
        deadline = time.time() + timeout_sec
        script = """
        (args) => {
            const modName = (args && args.modName) || "";
            const pref = (args && args.pref) || "";
            const btn = document.querySelector("#jsSearchButton");
            let modOk = false;
            try {
                if (modName && window.mdc && mdc.module && typeof mdc.module.getModule === "function") {
                    const mod = mdc.module.getModule(modName);
                    modOk = Boolean(mod && typeof mod.getList === "function");
                }
            } catch (e) {
                modOk = false;
            }
            let formOk = false;
            if (pref) {
                try {
                    const sel = `form[id^='${pref}'], form[name^='${pref}']`;
                    formOk = Boolean(document.querySelector(sel));
                } catch (e) {
                    formOk = false;
                }
            }
            return { btn: Boolean(btn), modOk, formOk };
        }
        """
        while time.time() < deadline:
            for page in list(self.context.pages):
                for frame in page.frames:
                    try:
                        data = frame.evaluate(script, {"modName": module_name, "pref": prefix})
                    except PlaywrightError:
                        continue
                    if isinstance(data, dict) and data.get("btn") and (data.get("modOk") or data.get("formOk")):
                        return True
            _maybe_sleep(0.2)
        return False

    def close(self):
        try:
            self.context.close()
        except Exception:
            pass
        try:
            self.browser.close()
        except Exception:
            pass
        if self._whale_proc:
            try:
                if self._whale_proc.poll() is None:
                    self._whale_proc.terminate()
                    self._whale_proc.wait(timeout=5)
            except Exception:
                try:
                    self._whale_proc.kill()
                except Exception:
                    pass
        try:
            self.play.stop()
        except Exception:
            pass

    def fetch_batch_data(self, bld: str, date_str: str, extra_params: dict | None = None) -> tuple[pd.DataFrame, str | None]:
        try:
            self.net_debug = ""
            self.capture_debug = ""
            self.last_response_meta = {}
            if self.sleep_sec:
                _maybe_sleep(self.sleep_sec)
            self._maybe_keepalive()
            if not self.login_ok:
                return pd.DataFrame(), "login_failed"
            use_page = os.environ.get("KRX_USE_PAGE_RESPONSE", "0").strip() == "1"
            if use_page:
                resp = self._capture_page_response(bld, date_str, extra_params)
                if resp:
                    status = int(resp.get("status", 200) or 200)
                    text = str(resp.get("body") or "")
                    trimmed = text.lstrip()
                    self.last_response_meta = {
                        "bld": bld,
                        "date": date_str,
                        "url": resp.get("url", ""),
                        "status": status,
                        "content_type": resp.get("content_type", ""),
                        "referer": resp.get("referer", ""),
                        "post_data": resp.get("post_data", ""),
                        "body_prefix": text[:200],
                    }
                    if status in (301, 302, 303, 307, 308):
                        self.capture_debug = self._dump_mdi_state(bld)
                        return (
                            pd.DataFrame(),
                            f"redirect:{status}:{resp.get('url','')}",
                        )
                    if trimmed.startswith("<"):
                        reason = _classify_html(text)
                        self.capture_debug = self._dump_mdi_state(bld)
                        return (
                            pd.DataFrame(),
                            f"html_response:{status}:{resp.get('url','')}:{reason}:{text[:200]}",
                        )
                    try:
                        data = json.loads(text)
                    except Exception:
                        self.capture_debug = self._dump_mdi_state(bld)
                        return (
                            pd.DataFrame(),
                            f"json_parse:{status}:{resp.get('url','')}:{text[:200]}",
                        )
                    output = data.get("output")
                    if output is None:
                        output = data.get("OutBlock_1")
                    if output is None:
                        output = data.get("outBlock1")
                    return pd.DataFrame(output or []), None
                detail = self.last_capture_error or "response_timeout"
                self.last_response_meta = {
                    "bld": bld,
                    "date": date_str,
                    "error": detail,
                    "net_last_seen": self.net_debug,
                }
                return pd.DataFrame(), f"capture_failed:{detail}"
            template = self._capture_request_template(bld, date_str, extra_params, force=False)
            if not template:
                detail = self.last_capture_error or "capture_failed"
                return pd.DataFrame(), f"capture_failed:{detail}"

            last_err = None
            for attempt in range(2):
                payload = {}
                template_payload = template.get("payload")
                if isinstance(template_payload, dict):
                    payload.update(template_payload)
                template_bld = ""
                if isinstance(template_payload, dict):
                    template_bld = str(template_payload.get("bld") or "")
                payload["bld"] = template_bld or bld
                _apply_date_params(payload, date_str)
                payload.setdefault("share", "1")
                payload.setdefault("money", "1")
                if extra_params:
                    payload.update(extra_params)
                if "mktId" not in payload:
                    payload["mktId"] = "ALL"

                url = template.get("url")
                if not url or not isinstance(url, str):
                    return pd.DataFrame(), "template_url_missing"
                referer = template.get("referer") or _make_referer(bld)
                headers = {
                    "Accept": self.headers["Accept"],
                    "X-Requested-With": self.headers["X-Requested-With"],
                    "Origin": "https://data.krx.co.kr",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Referer": referer,
                }
                template_headers = template.get("headers") or {}
                if isinstance(template_headers, dict):
                    for key in ("Accept", "X-Requested-With", "Origin", "Referer"):
                        if key in template_headers:
                            headers[key] = template_headers[key]
                if self.headers.get("User-Agent"):
                    headers["User-Agent"] = self.headers["User-Agent"]

                resp = self.context.request.post(
                    url,
                    form=payload,
                    headers=headers,
                )
                status = resp.status
                text = _decode_response(resp)
                trimmed = text.lstrip()
                if status in (301, 302, 303, 307, 308):
                    location = None
                    try:
                        location = resp.headers.get("location")
                    except Exception:
                        location = None
                    last_err = f"redirect:{status}:{url}:{location}"
                elif trimmed.startswith("<"):
                    reason = _classify_html(text)
                    last_err = f"html_response:{status}:{url}:{reason}:{text[:200]}"
                else:
                    try:
                        data = json.loads(text)
                    except Exception:
                        last_err = f"json_parse:{status}:{url}:{text[:200]}"
                    else:
                        output = data.get("output")
                        if output is None:
                            output = data.get("OutBlock_1")
                        if output is None:
                            output = data.get("outBlock1")
                        return pd.DataFrame(output or []), None
                if attempt == 0:
                    template = self._capture_request_template(
                        bld, date_str, extra_params, force=True
                    ) or template
                    continue
            return pd.DataFrame(), last_err
        except Exception as exc:
            return pd.DataFrame(), f"fetch_error:{exc}"


def _find_code_column(df: pd.DataFrame) -> str | None:
    for cand in ("ISU_SRT_CD", "ISU_CD", "STK_CD", "code"):
        if cand in df.columns:
            return cand
    return None


def _normalize_code(df: pd.DataFrame) -> pd.DataFrame:
    code_col = _find_code_column(df)
    if not code_col:
        return df
    out = df.copy()
    out["code"] = out[code_col].astype(str).str.replace("A", "", regex=False).str.zfill(6)
    return out


def _save_df(df: pd.DataFrame, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False, encoding="utf-8-sig")


def _decode_response(resp) -> str:
    raw = resp.body()
    content_type = resp.headers.get("content-type", "")
    charset = ""
    if "charset=" in content_type:
        charset = content_type.split("charset=")[-1].split(";")[0].strip()
    candidates = []
    if charset:
        candidates.append(charset)
    candidates.extend(["utf-8", "cp949", "euc-kr", "latin-1"])
    last_err = None
    for enc in candidates:
        try:
            return raw.decode(enc)
        except Exception as exc:
            last_err = exc
            continue
    # Fallback: replace invalid bytes to avoid crash.
    return raw.decode("utf-8", errors="replace")


def _apply_date_params(payload: dict, date_str: str) -> None:
    payload["trdDd"] = date_str
    for key in ("trdDd1", "trdDd2", "tradeDate", "tradeDt"):
        if key in payload:
            payload[key] = date_str
    if "strtDd" in payload:
        payload["strtDd"] = date_str
    if "endDd" in payload:
        payload["endDd"] = date_str


def _read_first_line(path: Path) -> str | None:
    if not path.exists():
        return None
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            with path.open("r", encoding=enc) as handle:
                line = handle.readline()
            return line.strip()
        except UnicodeDecodeError:
            continue
        except OSError:
            return None
    return None


def _parse_env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


def _file_hash(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.md5(data).hexdigest()


def _log_error(out_dir: Path, date_str: str, key: str, err: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "error.log"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    message = f"[{timestamp}] {date_str} {key}: {err}\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(message)


def _log_info(out_dir: Path, date_str: str, key: str, msg: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "error.log"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    message = f"[{timestamp}] {date_str} {key}: {msg}\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(message)


def _reset_error_log(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "error.log"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("w", encoding="utf-8") as handle:
        handle.write(f"[{timestamp}] run_start: reset_log\n")


def _classify_html(text: str) -> str:
    snippet = text[:500]
    lowered = snippet.lower()
    if "로그인" in snippet or "login" in lowered:
        return "login_required"
    if "회원" in snippet and "로그인" in snippet:
        return "login_required"
    if "data marketplace" in lowered or "데이터마켓" in snippet:
        return "marketplace"
    if "서비스 에러" in snippet or "에러페이지" in snippet:
        return "service_error"
    if "접근" in snippet and "제한" in snippet:
        return "access_denied"
    return "html"


def _first_existing(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for cand in candidates:
        if cand in df.columns:
            return cand
    return None


def _ensure_v49_columns(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "shares_out_daily" not in out.columns:
        shares_candidates = [
            "LIST_SHRS",
            "LIST_SHRS_CNT",
            "상장주식수",
            "LIST_SHRS_shares",
            "LIST_SHRS_CNT_shares",
            "상장주식수_shares",
        ]
        source = _first_existing(out, shares_candidates)
        if source:
            out["shares_out_daily"] = out[source]

    if "adj_close" not in out.columns:
        close_candidates = [
            "ADJ_CLSPRC",
            "TDD_CLSPRC",
            "CLSPRC",
            "CLOSE",
            "종가",
        ]
        source = _first_existing(out, close_candidates)
        if source:
            out["adj_close"] = out[source]

    if "market_cap" not in out.columns:
        mkt_candidates = [
            "MKTCAP",
            "MKTCAP_shares",
            "시가총액",
            "시가총액_shares",
        ]
        source = _first_existing(out, mkt_candidates)
        if source:
            out["market_cap"] = out[source]

    if "market_cap" not in out.columns and "adj_close" in out.columns and "shares_out_daily" in out.columns:
        out["market_cap"] = (
            pd.to_numeric(out["adj_close"], errors="coerce")
            * pd.to_numeric(out["shares_out_daily"], errors="coerce")
        )
    return out


def _error_code(err: str) -> str:
    if not err:
        return "OK"
    if err.startswith("html_response"):
        return "ERROR_HTML"
    if err.startswith("json_parse"):
        return "ERROR_JSON"
    if err.startswith("fetch_error"):
        return "ERROR_FETCH"
    if err.startswith("redirect"):
        return "ERROR_REDIRECT"
    return "ERROR"


def _apply_missing_policy(
    merged: pd.DataFrame,
    day_errors: dict[str, str],
) -> pd.DataFrame:
    out = merged.copy()
    dataset_suffixes = {
        "shares": "_shares",
        "investor": "_investor",
        "short": "_short",
    }
    for key, suffix in dataset_suffixes.items():
        cols = [c for c in out.columns if c.endswith(suffix)]
        if not cols:
            continue
        reason = "OK"
        if key in day_errors:
            reason = _error_code(day_errors[key])
        elif out[cols].isna().any().any():
            reason = f"NORMAL_MISSING_{key.upper()}"
        out[cols] = out[cols].fillna(0)
        out[f"missing_reason_{key}"] = reason

    for col in ("shares_out_daily", "market_cap"):
        if col not in out.columns:
            out[col] = 0
            out[f"missing_reason_{col}"] = "ERROR_MISSING_COLUMN"
        else:
            if out[col].isna().any():
                out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0)
                out[f"missing_reason_{col}"] = "ERROR_MISSING_VALUE"
            else:
                out[f"missing_reason_{col}"] = "OK"
    return out


def _build_v49_frame(merged: pd.DataFrame, date_str: str) -> tuple[pd.DataFrame, dict[str, str]]:
    v49 = pd.DataFrame()
    reason: dict[str, str] = {}
    v49["date"] = datetime.strptime(date_str, "%Y%m%d").strftime("%Y-%m-%d")
    if "code" in merged.columns:
        v49["code"] = merged["code"]
    else:
        v49["code"] = ""
        reason["code"] = "MISSING_SOURCE"

    def _assign(col_name: str, candidates: list[str]):
        source = _first_existing(merged, candidates)
        if source:
            series = pd.to_numeric(merged[source], errors="coerce")
            if series.isna().any():
                reason[col_name] = "ERROR_MISSING_VALUE"
                series = series.fillna(0)
            else:
                reason[col_name] = "OK"
            v49[col_name] = series
        else:
            reason[col_name] = "MISSING_SOURCE"
            v49[col_name] = 0

    _assign("adj_open", ["TDD_OPNPRC", "OPNPRC", "OPEN", "시가"])
    _assign("adj_high", ["TDD_HGPRC", "HGPRC", "HIGH", "고가"])
    _assign("adj_low", ["TDD_LWPRC", "LWPRC", "LOW", "저가"])
    _assign("adj_close", ["TDD_CLSPRC", "CLSPRC", "CLOSE", "종가", "adj_close"])
    _assign("volume", ["ACC_TRDVOL", "TRDVOL", "VOLUME", "거래량"])
    _assign("amount", ["ACC_TRDVAL", "TRDVAL", "VALUE", "거래대금"])
    _assign("shares_out_daily", ["shares_out_daily", "LIST_SHRS", "LIST_SHRS_CNT", "상장주식수"])
    _assign("market_cap", ["market_cap", "MKTCAP", "시가총액"])

    # Columns currently missing from MDC merge are filled with 0 and marked.
    for col_name in (
        "is_trading_suspended",
        "is_limit_reached",
        "frgn_net_amt",
        "frgn_hold_ratio",
        "inst_net_amt",
        "nps_net_amt",
        "dealer_net_amt",
        "short_volume",
        "short_loan_balance",
        "sector_code",
        "sector_index_close",
    ):
        if col_name not in v49.columns:
            v49[col_name] = 0
            reason[col_name] = "MISSING_SOURCE"

    # Ensure column order for v49 1-21.
    ordered = [
        "date",
        "code",
        "is_trading_suspended",
        "is_limit_reached",
        "adj_open",
        "adj_high",
        "adj_low",
        "adj_close",
        "volume",
        "amount",
        "shares_out_daily",
        "market_cap",
        "frgn_net_amt",
        "frgn_hold_ratio",
        "inst_net_amt",
        "nps_net_amt",
        "dealer_net_amt",
        "short_volume",
        "short_loan_balance",
        "sector_code",
        "sector_index_close",
    ]
    v49 = v49[ordered]
    return v49, reason


def _filter_blds(blds: dict[str, tuple[str, dict | None]]) -> dict[str, tuple[str, dict | None]]:
    keys_env = os.environ.get("KRX_BLD_KEYS", "").strip()
    if keys_env:
        allowed = {k.strip() for k in keys_env.split(",") if k.strip()}
        filtered = {k: v for k, v in blds.items() if k in allowed}
        return filtered or blds
    disable_env = os.environ.get("KRX_DISABLE_KEYS", "").strip()
    if disable_env:
        disabled = {k.strip() for k in disable_env.split(",") if k.strip()}
        filtered = {k: v for k, v in blds.items() if k not in disabled}
        return filtered or blds
    return blds


def _default_blds() -> dict[str, tuple[str, dict | None]]:
    blds = {
        "price": ("dbms/MDC/STAT/standard/MDCSTAT01501", {"mktId": "ALL"}),
    }
    if os.environ.get("KRX_ENABLE_ALL", "0").strip() == "1":
        blds.update(
            {
                "investor": ("dbms/MDC/STAT/standard/MDCSTAT02401", {"invstTpCd": "ALL", "mktId": "ALL"}),
                "short": ("dbms/MDC/STAT/issue/MDCSTAT10301", {"mktId": "ALL"}),
                "shares": ("dbms/MDC/STAT/standard/MDCSTAT01901", {"mktId": "ALL"}),
            }
        )
    return _filter_blds(blds)


def _is_price_only(blds: dict[str, tuple[str, dict | None]]) -> bool:
    return set(blds.keys()) == {"price"}


def _require_core(blds: dict[str, tuple[str, dict | None]]) -> bool:
    if os.environ.get("KRX_REQUIRE_CORE", "1").strip() == "0":
        return False
    return "price" in blds


def _is_partial_blds(blds: dict[str, tuple[str, dict | None]]) -> bool:
    keys = set(blds.keys())
    return keys not in ({"price"}, {"price", "investor", "short", "shares"})


def _load_trading_days(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    if not lines:
        return []
    header = lines[0].strip().lower()
    if header.startswith("date"):
        lines = lines[1:]
    days = [line.strip() for line in lines if line.strip()]
    return days


def _slice_trading_days(days: list[str], start_date: str, end_date: str) -> list[str]:
    return [d for d in days if start_date <= d <= end_date]


def collect_sample_calendar(
    scanner: KRXMDCScanner,
    days: list[str],
    target_days: int,
    out_dir: Path,
) -> bool:
    if target_days <= 0:
        return True
    blds = _default_blds()
    require_core = _require_core(blds)
    collected = 0
    for date_str in days:
        if _collect_day(scanner, date_str, out_dir, blds, require_core=require_core):
            collected += 1
        if collected >= target_days:
            break
    return collected >= target_days


def collect_full_calendar(
    scanner: KRXMDCScanner,
    days: list[str],
    out_dir: Path,
) -> None:
    blds = _default_blds()
    require_core = _require_core(blds)
    for date_str in days:
        _collect_day(scanner, date_str, out_dir, blds, require_core=require_core)


def _collect_day(
    scanner: KRXMDCScanner,
    date_str: str,
    out_dir: Path,
    blds: dict[str, tuple[str, dict | None]],
    require_core: bool = True,
) -> bool:
    if not scanner.login_ok:
        _log_error(out_dir, date_str, "login_failed", scanner.login_error or "login_failed")
        if scanner.login_error_url:
            _log_error(out_dir, date_str, "login_failed_url", scanner.login_error_url)
        if scanner.login_error_detail:
            _log_error(out_dir, date_str, "login_failed_detail", scanner.login_error_detail)
        return False
    _log_info(out_dir, date_str, "day_start", f"blds={','.join(blds.keys())}")
    day_dir = out_dir / date_str
    print(f"[day] {date_str}")
    day_data: dict[str, pd.DataFrame] = {}
    day_errors: dict[str, str] = {}

    for key, (bld, extra) in blds.items():
        _log_info(out_dir, date_str, f"{key}_start", f"bld={bld} extra={extra}")
        df, err = scanner.fetch_batch_data(bld, date_str, extra_params=extra)
        print(f"  {key}: rows={len(df)} cols={len(df.columns)}")
        if scanner.last_response_meta:
            try:
                meta = json.dumps(scanner.last_response_meta, ensure_ascii=True)
            except Exception:
                meta = str(scanner.last_response_meta)
            _log_info(out_dir, date_str, f"{key}_response", meta)
        if err:
            day_errors[key] = err
            print(f"  [error] {key}: {err}")
            _log_error(out_dir, date_str, key, err)
            if scanner.capture_debug:
                debug_text = scanner.capture_debug
                if len(debug_text) > 2000:
                    debug_text = debug_text[:2000]
                _log_error(out_dir, date_str, f"{key}_capture_debug", debug_text)
            if scanner.net_debug:
                debug_text = scanner.net_debug
                if len(debug_text) > 2000:
                    debug_text = debug_text[:2000]
                _log_error(out_dir, date_str, f"{key}_net_last_seen", debug_text)
        elif df.empty:
            _log_info(out_dir, date_str, f"{key}_empty", "rows=0 cols=0")
        if not df.empty:
            _save_df(df, day_dir / f"{key}.csv")
        day_data[key] = df

    price_df = day_data.get("price", pd.DataFrame())
    shares_df = day_data.get("shares", pd.DataFrame())
    core_keys = [key for key in ("price", "shares") if key in blds]
    missing_core = [key for key in core_keys if day_data.get(key, pd.DataFrame()).empty]
    if require_core and core_keys and missing_core:
        if _is_non_trading_day(date_str):
            print("  -> empty data on holiday/weekend, skip day")
            return False
        core_counts = " ".join(
            f"{key}_rows={len(day_data.get(key, pd.DataFrame()))}" for key in core_keys
        )
        _log_error(
            out_dir,
            date_str,
            "core_missing",
            f"missing={','.join(missing_core)} {core_counts}",
        )
        print("  -> core data missing (not a holiday)")
        return False

    if _is_price_only(blds):
        merged = _normalize_code(price_df)
        if not merged.empty:
            _save_df(merged, day_dir / "merged.csv")
        _log_info(out_dir, date_str, "day_end", "price_only")
        return True

    merged = _normalize_code(price_df)
    for key in ("shares", "investor", "short"):
        df = _normalize_code(day_data.get(key, pd.DataFrame()))
        if df.empty:
            continue
        merged = merged.merge(df, on="code", how="left", suffixes=("", f"_{key}"))

    merged = _ensure_v49_columns(merged)
    merged = _apply_missing_policy(merged, day_errors)
    missing_cols = [col for col in ("shares_out_daily", "market_cap") if col not in merged.columns]
    if missing_cols:
        _log_error(out_dir, date_str, "v49_missing", f"missing={missing_cols}")

    _save_df(merged, day_dir / "merged.csv")
    v49_df, v49_reason = _build_v49_frame(merged, date_str)
    _save_df(v49_df, day_dir / "v49.csv")
    try:
        with (day_dir / "v49_reason.json").open("w", encoding="utf-8") as handle:
            json.dump(v49_reason, handle, ensure_ascii=True, indent=2)
    except Exception:
        pass
    missing_sources = [k for k, v in v49_reason.items() if v != "OK"]
    if missing_sources:
        _log_error(out_dir, date_str, "v49_reason", f"missing={missing_sources}")
    return True


def collect_sample(
    scanner: KRXMDCScanner,
    start_date: str,
    target_days: int,
    out_dir: Path,
    max_calendar_days: int,
) -> bool:
    scanner.template_dir = out_dir
    blds = _default_blds()
    require_core = _require_core(blds)

    cursor = datetime.strptime(start_date, "%Y%m%d")
    collected = 0
    attempted = 0
    while collected < target_days:
        if attempted >= max_calendar_days:
            print(f"[stop] reached max_calendar_days={max_calendar_days} without enough trading days")
            break
        date_str = cursor.strftime("%Y%m%d")
        attempted += 1
        if _collect_day(scanner, date_str, out_dir, blds, require_core=require_core):
            collected += 1
        cursor += timedelta(days=1)
    return collected >= target_days


def collect_full(
    scanner: KRXMDCScanner,
    start_date: str,
    end_date: str,
    out_dir: Path,
) -> None:
    scanner.template_dir = out_dir
    blds = _default_blds()
    require_core = _require_core(blds)
    cursor = datetime.strptime(start_date, "%Y%m%d")
    end_dt = datetime.strptime(end_date, "%Y%m%d")
    while cursor <= end_dt:
        date_str = cursor.strftime("%Y%m%d")
        _collect_day(scanner, date_str, out_dir, blds, require_core=require_core)
        cursor += timedelta(days=1)


def verify_minimum(
    scanner: KRXMDCScanner,
    out_dir: Path,
    dates: list[str],
    tickers: list[str],
) -> bool:
    if os.environ.get("KRX_SKIP_VERIFY", "0").strip() == "1":
        print("[verify] skipped via KRX_SKIP_VERIFY=1")
        return True
    active_blds = _default_blds()
    if _is_price_only(active_blds):
        for date_str in dates:
            price_path = out_dir / date_str / "price.csv"
            if not price_path.exists():
                _log_error(out_dir, date_str, "verify_missing", "price.csv_missing")
                return False
            try:
                df = pd.read_csv(price_path, nrows=1)
            except Exception:
                _log_error(out_dir, date_str, "verify_missing", "price.csv_read_failed")
                return False
            if df.empty:
                _log_error(out_dir, date_str, "verify_missing", "price.csv_empty")
                return False
        return True
    required_cols = [
        "date",
        "code",
        "is_trading_suspended",
        "is_limit_reached",
        "adj_open",
        "adj_high",
        "adj_low",
        "adj_close",
        "volume",
        "amount",
        "shares_out_daily",
        "market_cap",
        "frgn_net_amt",
        "frgn_hold_ratio",
        "inst_net_amt",
        "nps_net_amt",
        "dealer_net_amt",
        "short_volume",
        "short_loan_balance",
        "sector_code",
        "sector_index_close",
    ]
    hashes_before: dict[str, str] = {}
    for date_str in dates:
        v49_path = out_dir / date_str / "v49.csv"
        if not v49_path.exists():
            _log_error(out_dir, date_str, "verify_missing", "v49.csv_missing")
            return False
        df = pd.read_csv(v49_path, dtype=str)
        for col in required_cols:
            if col not in df.columns:
                _log_error(out_dir, date_str, "verify_missing", f"col_missing:{col}")
                return False
        subset = df[df["code"].isin(tickers)]
        if subset.empty:
            _log_error(out_dir, date_str, "verify_missing", "ticker_subset_empty")
            return False
        for col in required_cols:
            if subset[col].isna().any():
                _log_error(out_dir, date_str, "verify_nan", f"{col}")
                return False
        hashes_before[date_str] = _file_hash(v49_path)

    # Re-collect the same dates to confirm reproducibility.
    blds = _default_blds()
    if set(blds.keys()) != {"price", "investor", "short", "shares"}:
        _log_error(out_dir, dates[0], "verify_skipped", "partial_sources")
        print("[verify] skipped because sources are partial")
        return True
    for date_str in dates:
        _collect_day(scanner, date_str, out_dir, blds)
        v49_path = out_dir / date_str / "v49.csv"
        if v49_path.exists():
            if hashes_before.get(date_str) != _file_hash(v49_path):
                _log_error(out_dir, date_str, "verify_mismatch", "hash_changed")
                return False
    return True


def parse_args() -> argparse.Namespace:
    today = datetime.now().strftime("%Y%m%d")
    p = argparse.ArgumentParser(description="KRX MDC batch sample collector")
    p.add_argument("--start-date", type=str, default="20100104")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--out-dir", type=str, default="krx_batch_sample")
    p.add_argument("--max-calendar-days", type=int, default=60)
    p.add_argument("--full-start-date", type=str, default="20100104")
    p.add_argument("--full-end-date", type=str, default=today)
    p.add_argument("--calendar-path", type=str, default="")
    return p.parse_args()


def main():
    args = parse_args()
    out_dir = Path(args.out_dir)
    _reset_error_log(out_dir)
    _log_info(
        out_dir,
        "RUN",
        "env",
        f"KRX_USE_PAGE_RESPONSE={os.environ.get('KRX_USE_PAGE_RESPONSE','')} "
        f"KRX_SKIP_VERIFY={os.environ.get('KRX_SKIP_VERIFY','')} "
        f"KRX_SKIP_FULL={os.environ.get('KRX_SKIP_FULL','')} "
        f"KRX_ENABLE_ALL={os.environ.get('KRX_ENABLE_ALL','')} "
        f"WHALE_REMOTE_DEBUG_PORT={os.environ.get('WHALE_REMOTE_DEBUG_PORT','')} "
        f"CALENDAR_PATH={args.calendar_path}",
    )
    scanner = KRXMDCScanner()
    scanner.log_dir = out_dir
    try:
        calendar_path = args.calendar_path.strip()
        if calendar_path:
            days = _load_trading_days(Path(calendar_path))
            if not days:
                print(f"[calendar] no days loaded from {calendar_path}")
                return
            sample_days = _slice_trading_days(days, args.start_date, args.full_end_date)
            sample_ok = collect_sample_calendar(scanner, sample_days, args.days, out_dir)
        else:
            sample_ok = collect_sample(
                scanner,
                args.start_date,
                args.days,
                out_dir,
                args.max_calendar_days,
            )
        if not sample_ok:
            print("[full] sample failed, skip full range collection")
            return

        base_dt = datetime.strptime(args.start_date, "%Y%m%d")
        default_verify_dates = [
            args.start_date,
            (base_dt + timedelta(days=1)).strftime("%Y%m%d"),
            "20200319",
        ]
        verify_dates = _parse_env_list("KRX_VERIFY_DATES", default_verify_dates)
        verify_tickers = _parse_env_list(
            "KRX_VERIFY_TICKERS",
            ["005930", "000660", "035420", "068270", "051910"],
        )
        if verify_minimum(scanner, out_dir, verify_dates, verify_tickers):
            active_blds = _default_blds()
            if os.environ.get("KRX_SKIP_FULL", "0").strip() == "1" or _is_partial_blds(active_blds):
                print("[full] skipped (partial sources or KRX_SKIP_FULL=1)")
                return
            print("[full] verification ok, start full range collection")
            if calendar_path:
                full_days = _slice_trading_days(days, args.full_start_date, args.full_end_date)
                collect_full_calendar(scanner, full_days, out_dir)
            else:
                collect_full(
                    scanner,
                    args.full_start_date,
                    args.full_end_date,
                    out_dir,
                )
        else:
            print("[full] verification failed, skip full range collection")
    finally:
        scanner.close()


if __name__ == "__main__":
    main()
