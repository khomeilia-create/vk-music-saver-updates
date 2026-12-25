"""One-click VK login for the portable build.

Opens the real vk.ru login page in a system browser (Edge or Chrome via
Playwright, using a dedicated profile inside the app data folder).  The user
logs in there themselves (VK ID: password / code / QR).  As soon as VK sets its
session cookies (``p`` + ``remixsid``), they are copied to ``vk_cookies.json``
and the login window closes.

The app never sees or stores the password.  Also supports pasting a raw
``Cookie`` header as a fallback for browsers other than Edge/Chrome.
"""

from __future__ import annotations

import re
import threading
import time

import vk_web

LOGIN_TIMEOUT = 300  # seconds to wait for the user to sign in
_LOCK = threading.Lock()
_STATE = {"active": False, "stage": "idle", "error": ""}


def status() -> dict:
    with _LOCK:
        st = dict(_STATE)
    st["authorized"] = vk_web.has_session()
    return st


def _set(**kw):
    with _LOCK:
        _STATE.update(kw)


def start() -> dict:
    with _LOCK:
        if _STATE.get("active"):
            return {"ok": True, "stage": "already_running"}
        _STATE.update(active=True, stage="opening", error="")
    threading.Thread(target=_run, daemon=True, name="vk-browser-login").start()
    return {"ok": True, "stage": "opening"}


def _record(c: dict) -> dict:
    return {
        "name": c.get("name"),
        "value": c.get("value"),
        "domain": c.get("domain") or ".vk.ru",
        "path": c.get("path") or "/",
        "secure": bool(c.get("secure", True)),
        "httpOnly": bool(c.get("httpOnly", False)),
        "expires": c.get("expires") if c.get("expires") not in (None, -1) else -1,
    }


def _run() -> None:
    ctx = None
    saved = False
    try:
        from playwright.sync_api import sync_playwright

        profile_dir = vk_web.DATA_DIR / "browser-profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            last_err = None
            for channel in ("msedge", "chrome"):
                try:
                    ctx = p.chromium.launch_persistent_context(
                        str(profile_dir),
                        channel=channel,
                        headless=False,
                        viewport={"width": 1180, "height": 840},
                        locale="ru-RU",
                        args=["--no-first-run", "--no-default-browser-check"],
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    ctx = None
            if ctx is None:
                raise RuntimeError(
                    "Не удалось открыть Edge или Chrome. " + str(last_err or "")[:160]
                )
            _set(stage="waiting", error="")
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
            deadline = time.time() + LOGIN_TIMEOUT
            closed = False
            while time.time() < deadline:
                time.sleep(1.5)
                try:
                    cookies = ctx.cookies()
                except Exception:
                    closed = True
                    break
                has_session = any(
                    c.get("name") in ("remixsid", "remixnsid", "remixdsid") and c.get("value")
                    for c in cookies
                )
                has_p = any(c.get("name") == "p" and c.get("value") for c in cookies)
                if has_session and has_p:
                    _set(stage="saving")
                    vk_cookies = [
                        _record(c)
                        for c in cookies
                        if "vk.ru" in (c.get("domain") or "") or "vk.com" in (c.get("domain") or "")
                    ]
                    vk_web.save_cookies(vk_cookies)
                    saved = True
                    break
            try:
                ctx.close()
            except Exception:
                pass
            if saved:
                try:
                    vk_web.refresh_token(force=True)
                    _set(active=False, stage="success", error="")
                except Exception as exc:  # noqa: BLE001
                    _set(active=False, stage="error", error="VK не принял сессию: " + str(exc)[:180])
            else:
                msg = (
                    "Окно входа закрыто. Нажми «Войти через VK» ещё раз."
                    if closed or time.time() < deadline
                    else "Время ожидания входа истекло. Нажми «Войти через VK» ещё раз."
                )
                _set(active=False, stage="error", error=msg)
    except Exception as exc:  # noqa: BLE001
        try:
            if ctx is not None:
                ctx.close()
        except Exception:
            pass
        _set(active=False, stage="error", error=str(exc)[:300] or "Ошибка входа")


def import_cookie_header(raw: str) -> dict:
    """Fallback: accept a raw ``Cookie:`` header (or name=value; pairs) copied from DevTools."""
    raw = (raw or "").strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    pairs = []
    for part in raw.replace("\r", ";").replace("\n", ";").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip().strip('"')
        if name and value:
            pairs.append((name, value))
    names = {n for n, _ in pairs}
    if not ({"remixsid", "remixnsid", "remixdsid"} & names) or "p" not in names:
        return {"ok": False, "error": "В строке нет нужных cookies vk.com (p и remixsid). Скопируй заголовок Cookie запроса web_token целиком."}
    records = []
    for name, value in pairs:
        domain = ".login.vk.ru" if name in ("p", "sui") else ".vk.ru"
        records.append({"name": name, "value": value, "domain": domain, "path": "/", "secure": True, "httpOnly": True, "expires": -1})
    vk_web.save_cookies(records)
    try:
        vk_web.refresh_token(force=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "Cookies получены, но VK не выдал токен: " + str(exc)[:180]}
    return {"ok": True, "authorized": True}
