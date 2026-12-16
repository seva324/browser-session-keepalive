"""Reusable persistent browser session auth, locking, health, and keepalive template.

Designed for Playwright persistent Chrome contexts (`channel="chrome"` / `"chromium"`).
Adapt `AuthConfig`, `classify_api_status`, and DOM selectors to your target site.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import plistlib
import sys
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


class RiskControlError(Exception):
    """Raised when the target site triggers anti-bot or captcha verification."""


class LoginRequiredError(Exception):
    """Raised when session/cookies are expired or login is required."""


@dataclass(frozen=True)
class AuthConfig:
    """Site-specific paths, URLs, and cookie/DOM rules."""

    home_url: str
    keepalive_secondary_url: str
    site_domain: str
    login_url_keywords: tuple[str, ...] = ("login", "passport", "signin")
    required_session_cookies: tuple[str, ...] = ("cookie2",)
    nick_cookie_name: str = "tracknick"
    login_button_texts: tuple[str, ...] = ("登录", "请登录", "立即登录", "Sign in", "Log in")
    block_page_keywords: tuple[str, ...] = ("非法访问",)
    profile_dir: str = "state/chrome-profile"
    lock_path: str = "state/chrome-profile.lock"
    # Keep health JSON in a subdirectory so flat `state/*.json` account scanners ignore it.
    health_path: str = "state/auth/health.json"
    state_file: str = "browser_state.json"
    timezone: str = "Asia/Shanghai"
    browser_channel: str = "chrome"
    env_ua_var: str = "BROWSER_USER_AGENT"
    extra_init_script: str = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    auth_error_codes: tuple[str, ...] = field(
        default_factory=lambda: (
            "FAIL_SYS_SESSION_EXPIRED",
            "FAIL_SYS_TOKEN_EXPIRED",
            "ERRCODE_AUTH_REJECT",
            "UNAUTHORIZED",
        )
    )
    risk_error_codes: tuple[str, ...] = field(
        default_factory=lambda: (
            "FAIL_SYS_USER_VALIDATE",
            "RGV587_ERROR",
            "CAPTCHA_REQUIRED",
        )
    )


def now_iso(tz_name: str = "Asia/Shanghai") -> str:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name)).isoformat()
        except Exception:
            pass
    return datetime.now().isoformat()


def atomic_write_json(path: str | Path, data: Any, *, mode: int = 0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with contextlib.suppress(OSError):
            os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextmanager
def profile_lock(lock_path: str | Path, timeout_s: float = 120.0):
    """Cross-process exclusive file lock for a persistent browser profile."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield path
        return
    fh = open(path, "a+", encoding="utf-8")
    deadline = time.monotonic() + max(0.1, timeout_s)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for profile lock: {path}")
                time.sleep(0.2)
        yield path
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


@asynccontextmanager
async def async_profile_lock(lock_path: str | Path, timeout_s: float = 120.0):
    """Non-blocking async file lock so the event loop remains responsive."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield path
        return
    fh = open(path, "a+", encoding="utf-8")
    deadline = time.monotonic() + max(0.1, timeout_s)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for profile lock: {path}")
                await asyncio.sleep(0.2)
        yield path
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def classify_api_status(status_value: Any, config: AuthConfig) -> tuple[str, str]:
    """Classify business API status before treating empty payloads as zero results."""
    if not status_value:
        return ("empty", "")
    text = (
        " ".join(str(x) for x in status_value)
        if isinstance(status_value, (list, tuple))
        else str(status_value)
    )
    for code in config.auth_error_codes:
        if code in text:
            return ("auth", code)
    for code in config.risk_error_codes:
        if code in text:
            return ("risk", code)
    if "SUCCESS" in text.upper() or text.strip() in ("0", "ok", "OK"):
        return ("ok", "SUCCESS")
    return ("unknown", text[:200])


def detect_chrome_version() -> str:
    if sys.platform == "darwin":
        plist_path = Path("/Applications/Google Chrome.app/Contents/Info.plist")
        if plist_path.exists():
            try:
                with plist_path.open("rb") as fh:
                    info = plistlib.load(fh)
                version = str(info.get("CFBundleShortVersionString") or "").strip()
                major = version.split(".")[0]
                if major.isdigit():
                    return f"{major}.0.0.0"
            except Exception:
                pass
    return "150.0.0.0"


def build_headless_user_agent(override: str = "") -> str:
    if override.strip():
        return override.strip()
    chrome_ver = detect_chrome_version()
    if sys.platform == "darwin":
        platform_token = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys.platform == "win32":
        platform_token = "Windows NT 10.0; Win64; x64"
    else:
        platform_token = "X11; Linux x86_64"
    return (
        f"Mozilla/5.0 ({platform_token}) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{chrome_ver} Safari/537.36"
    )


def build_persistent_launch_args(crash_dumps_dir: str) -> list[str]:
    return [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--disable-features=IsolateOrigins,site-per-process,Crashpad",
        f"--crash-dumps-dir={crash_dumps_dir}",
    ]


def build_persistent_context_kwargs(
    config: AuthConfig,
    *,
    headless: bool,
    args: list[str],
    locale: str = "zh-CN",
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "headless": headless,
        "args": list(args) + [f"--lang={locale}"],
        "viewport": {"width": 1440, "height": 900},
        "locale": locale,
        "timezone_id": config.timezone,
        "color_scheme": "light",
    }
    ua_override = (os.getenv(config.env_ua_var) or "").strip()
    # Override User-Agent only in headless mode (to mask HeadlessChrome) or when explicitly set;
    # in headed mode let real Chrome emit its native UA and Sec-CH-UA headers.
    if headless or ua_override:
        kwargs["user_agent"] = build_headless_user_agent(ua_override)
    if config.browser_channel:
        kwargs["channel"] = config.browser_channel
    return kwargs


def _extract_cookie_map(cookies: list[dict[str, Any]], domain_substr: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for c in cookies or []:
        name = c.get("name")
        val = c.get("value")
        domain = str(c.get("domain") or "")
        if name and val and (domain_substr in domain or not domain):
            result[str(name)] = str(val)
    return result


async def seed_profile_from_state_file(
    context: Any,
    state_file: str,
    config: AuthConfig,
) -> int:
    """Re-seed session cookies (`expires=-1`) into the persistent profile on cold boot."""
    if not state_file or not os.path.exists(state_file):
        return 0
    existing = _extract_cookie_map(await context.cookies(), config.site_domain)
    if all(existing.get(name) for name in config.required_session_cookies):
        return 0

    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return 0

    raw_cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(raw_cookies, list) or not raw_cookies:
        return 0

    now_ts = time.time()
    sanitized = []
    for c in raw_cookies:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and 0 < exp < now_ts:
            continue
        secure = bool(c.get("secure", False))
        item: dict[str, Any] = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": str(c.get("domain") or f".{config.site_domain}"),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": secure,
        }
        same_site = c.get("sameSite")
        if same_site in ("Strict", "Lax") or (same_site == "None" and secure):
            item["sameSite"] = same_site
        if isinstance(exp, (int, float)) and exp > 0:
            item["expires"] = float(exp)
        sanitized.append(item)

    if not sanitized:
        return 0
    try:
        await context.add_cookies(sanitized)
        return len(sanitized)
    except Exception:
        added = 0
        for item in sanitized:
            try:
                await context.add_cookies([item])
                added += 1
            except Exception:
                continue
        return added


async def export_context_state(context: Any, state_file: str, config: AuthConfig) -> None:
    """Atomically write cookies (preserving session cookies) with strict 0600 permissions."""
    if not state_file:
        return
    state = await context.storage_state()
    payload = {
        "cookies": state.get("cookies", []),
        "origins": [],
        "exported_at": now_iso(config.timezone),
    }
    atomic_write_json(state_file, payload, mode=0o600)


def write_auth_health(
    ok: bool,
    config: AuthConfig,
    *,
    nick: str = "",
    error: str = "",
    source: str = "keepalive",
) -> dict[str, Any]:
    payload = {
        "ok": bool(ok),
        "nick": nick,
        "error": error,
        "source": source,
        "checked_at": now_iso(config.timezone),
    }
    atomic_write_json(config.health_path, payload, mode=0o644)
    return payload


def read_auth_health(config: AuthConfig) -> dict[str, Any]:
    path = Path(config.health_path)
    if not path.exists():
        return {"ok": False, "nick": "", "error": "not_checked", "checked_at": None}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "nick": "", "error": f"health_read_error: {exc}", "checked_at": None}


async def check_page_logged_in(
    page: Any,
    context: Any,
    config: AuthConfig,
) -> tuple[bool, str, str]:
    """Deterministic multi-signal check: URL domain -> session cookies -> DOM header/block."""
    url = (getattr(page, "url", "") or "").lower()
    if not url or url.startswith("about:blank"):
        return (False, "", "page_not_loaded")
    if any(kw in url for kw in config.login_url_keywords):
        return (False, "", f"redirected_to_login: {page.url}")
    if config.site_domain not in url:
        return (False, "", f"unexpected_domain: {page.url}")

    cookies = _extract_cookie_map(await context.cookies(), config.site_domain)
    missing = [name for name in config.required_session_cookies if not cookies.get(name)]
    if missing:
        return (False, "", f"missing_session_cookies: {','.join(missing)}")

    try:
        dom_info = await page.evaluate(
            """({ loginTexts, blockKeywords }) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                const els = Array.from(document.querySelectorAll('a, button, div, span'));
                const loginSet = new Set(loginTexts);
                const loginEls = els.filter(el => {
                    if (!isVisible(el)) return false;
                    const t = (el.innerText || '').trim();
                    if (!loginSet.has(t)) return false;
                    return el.getBoundingClientRect().top < 200;
                });
                const nickEl = els.find(el => {
                    const cls = (el.className || '').toString();
                    if (!cls.includes('nick') && !cls.includes('userName') && !cls.includes('user-name')) return false;
                    if (!isVisible(el)) return false;
                    const t = (el.innerText || '').trim();
                    return t && !loginSet.has(t);
                });
                const bodyText = document.body ? (document.body.innerText || '') : '';
                const blocked = blockKeywords.some(k => bodyText.includes(k));
                return {
                    hasHeaderLogin: loginEls.length > 0,
                    nickText: nickEl ? (nickEl.innerText || '').trim() : '',
                    blocked,
                    bodyLength: bodyText.length,
                };
            }""",
            {
                "loginTexts": list(config.login_button_texts),
                "blockKeywords": list(config.block_page_keywords),
            },
        )
    except Exception as exc:
        return (False, "", f"dom_eval_error: {exc}")

    if dom_info.get("blocked"):
        return (False, "", "blocked_by_anti_bot_page")
    if int(dom_info.get("bodyLength") or 0) < 20:
        return (False, "", "empty_page_body")

    nick = (dom_info.get("nickText") or "").strip()
    if not nick and config.nick_cookie_name and cookies.get(config.nick_cookie_name):
        nick = unquote(cookies[config.nick_cookie_name]).strip()

    if dom_info.get("hasHeaderLogin"):
        return (False, nick, "header_still_shows_login")

    return (True, nick or "logged_in", "ok")


def _pick_site_page(context: Any, config: AuthConfig) -> Any:
    pages = list(getattr(context, "pages", []) or [])
    for pg in pages:
        url = (getattr(pg, "url", "") or "").lower()
        if config.site_domain in url and not any(kw in url for kw in config.login_url_keywords):
            return pg
    return pages[0] if pages else None


async def keepalive_async(
    config: AuthConfig,
    *,
    headless: bool = True,
    alert_fn: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """Visit low-risk pages in the persistent profile, verify session, and refresh cookies."""
    from playwright.async_api import async_playwright

    prof = str(Path(config.profile_dir))
    Path(prof).mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(prof, 0o700)
    crash_dir = os.path.join(tempfile.gettempdir(), "chromium-crashpad")
    os.makedirs(crash_dir, exist_ok=True)
    ctx_kwargs = build_persistent_context_kwargs(
        config,
        headless=headless,
        args=build_persistent_launch_args(crash_dir),
    )

    try:
        lock_ctx = async_profile_lock(config.lock_path)
        await lock_ctx.__aenter__()
    except TimeoutError as exc:
        return {
            "ok": True,
            "skipped": True,
            "reason": f"profile_busy: {exc}",
            "nick": "",
            "error": "",
            "source": "keepalive",
            "checked_at": now_iso(config.timezone),
            "profile_dir": prof,
        }

    try:
        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(prof, **ctx_kwargs)
            try:
                if config.extra_init_script:
                    await context.add_init_script(config.extra_init_script)
                seeded = await seed_profile_from_state_file(context, config.state_file, config)
                page = _pick_site_page(context, config) or await context.new_page()
                await page.goto(config.home_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2.5)
                ok, nick, reason = await check_page_logged_in(page, context, config)
                if not ok:
                    with contextlib.suppress(Exception):
                        await page.reload(wait_until="domcontentloaded", timeout=20000)
                        await asyncio.sleep(2.0)
                        ok, nick, reason = await check_page_logged_in(page, context, config)
                if ok and config.keepalive_secondary_url:
                    with contextlib.suppress(Exception):
                        await page.goto(config.keepalive_secondary_url, wait_until="domcontentloaded", timeout=20000)
                        await asyncio.sleep(2.0)
                        ok2, nick2, reason2 = await check_page_logged_in(page, context, config)
                        if ok2:
                            ok, nick, reason = ok2, nick2, reason2
                        else:
                            await page.goto(config.home_url, wait_until="domcontentloaded", timeout=20000)
                            await asyncio.sleep(1.5)
                            ok, nick, reason = await check_page_logged_in(page, context, config)

                if ok:
                    await export_context_state(context, config.state_file, config)
                    health = write_auth_health(True, config, nick=nick, source="keepalive")
                    return {**health, "seeded": seeded, "profile_dir": prof}

                health = write_auth_health(False, config, nick=nick, error=reason, source="keepalive")
                if alert_fn is not None:
                    alert_fn(f"Browser session expired ({reason}). Please run interactive login.")
                return {**health, "seeded": seeded, "profile_dir": prof}
            finally:
                await context.close()
    finally:
        await lock_ctx.__aexit__(None, None, None)


async def login_async(config: AuthConfig, *, timeout_s: int = 300) -> dict[str, Any]:
    """Open headed persistent Chrome for interactive login without interrupting QR flows."""
    from playwright.async_api import async_playwright

    prof = str(Path(config.profile_dir))
    Path(prof).mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(prof, 0o700)
    crash_dir = os.path.join(tempfile.gettempdir(), "chromium-crashpad")
    os.makedirs(crash_dir, exist_ok=True)
    ctx_kwargs = build_persistent_context_kwargs(
        config,
        headless=False,
        args=build_persistent_launch_args(crash_dir),
    )

    key_cookie = config.required_session_cookies[0] if config.required_session_cookies else ""

    async with async_profile_lock(config.lock_path):
        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(prof, **ctx_kwargs)
            try:
                if config.extra_init_script:
                    await context.add_init_script(config.extra_init_script)
                await seed_profile_from_state_file(context, config.state_file, config)
                page = _pick_site_page(context, config) or await context.new_page()
                await page.goto(config.home_url, wait_until="domcontentloaded", timeout=30000)

                async def _finish(detected_nick: str) -> dict[str, Any]:
                    await export_context_state(context, config.state_file, config)
                    health = write_auth_health(True, config, nick=detected_nick, source="login")
                    return {**health, "profile_dir": prof}

                initial_cookie = (
                    _extract_cookie_map(await context.cookies(), config.site_domain).get(key_cookie, "")
                    if key_cookie
                    else ""
                )
                deadline = time.monotonic() + timeout_s
                last_reason = ""
                reloaded_after_login = False

                while time.monotonic() < deadline:
                    await asyncio.sleep(2.0)
                    candidate = _pick_site_page(context, config) or page
                    try:
                        if candidate.is_closed():
                            candidate = await context.new_page()
                            await candidate.goto(config.home_url, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        candidate = page

                    ok, nick, reason = await check_page_logged_in(candidate, context, config)
                    if ok:
                        return await _finish(nick)

                    if key_cookie and not reloaded_after_login:
                        current_cookie = _extract_cookie_map(
                            await context.cookies(), config.site_domain
                        ).get(key_cookie, "")
                        if current_cookie and current_cookie != initial_cookie:
                            await asyncio.sleep(2.0)
                            candidate = _pick_site_page(context, config) or candidate
                            ok, nick, reason = await check_page_logged_in(candidate, context, config)
                            if ok:
                                return await _finish(nick)
                            with contextlib.suppress(Exception):
                                await candidate.reload(wait_until="domcontentloaded", timeout=15000)
                                await asyncio.sleep(1.5)
                                reloaded_after_login = True
                                ok, nick, reason = await check_page_logged_in(candidate, context, config)
                                if ok:
                                    return await _finish(nick)

                    last_reason = reason

                raise TimeoutError(f"Login timed out after {timeout_s}s; last state: {last_reason}")
            finally:
                await context.close()
