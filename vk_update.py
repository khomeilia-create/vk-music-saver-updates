"""Auto-update for VK Music Saver (portable friend build).

Updates live in a public GitHub repository
(``khomeilia-create/vk-music-saver-updates``): ``update.json`` lists the new
version and SHA-256 of every file, the files themselves are fetched from
raw.githubusercontent.com.  Nothing personal is stored there — only app code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
from pathlib import Path

import requests

APP_DIR = Path(__file__).resolve().parent
VERSION_FILE = APP_DIR / "VERSION"

REPO_OWNER = "khomeilia-create"
REPO_NAME = "vk-music-saver-updates"
BRANCH = "main"
_RAW_BASE = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{BRANCH}/"
UPDATE_URL = os.environ.get("VKSAVER_UPDATE_URL") or (_RAW_BASE + "update.json")
_API_BASE = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/contents/"
_USE_API = not os.environ.get("VKSAVER_UPDATE_URL")

# only these files are ever replaced by an update (runtime/deps are not)
UPDATE_FILES = (
    "app.py", "vk_web.py", "vk_login.py", "vk_update.py", "ui.html", "assets/icon.ico",
    "assets/fonts/onest-cyrillic.woff2", "assets/fonts/onest-latin.woff2",
    "assets/fonts/jbmono-cyrillic.woff2", "assets/fonts/jbmono-latin.woff2",
)

_UA = {"User-Agent": "VKMusicSaver-Updater/1.0", "Cache-Control": "no-cache", "Pragma": "no-cache"}


def current_version() -> str:
    try:
        v = VERSION_FILE.read_text(encoding="utf-8").strip()
        return v or "0.0.0"
    except Exception:
        return "0.0.0"


def _vt(v) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v))) or (0,)


def _base_url() -> str:
    try:
        return UPDATE_URL.rsplit("/", 1)[0] + "/"
    except Exception:
        return _RAW_BASE


def _get(url: str, params: dict | None = None, timeout: int = 15):
    return requests.get(url, params=params, headers=_UA, timeout=timeout)


def _api_get(path: str, timeout: int = 15) -> bytes:
    """Fresh file contents via GitHub Contents API (CDN-raw can lag up to ~5 min)."""
    url = _API_BASE + urllib.parse.quote(path)
    headers = {
        "User-Agent": "VKMusicSaver-Updater/1.0",
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
        "Cache-Control": "no-cache",
    }
    r = requests.get(url, params={"ref": BRANCH, "t": str(int(time.time()))}, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.content


def check(timeout: int = 10) -> dict:
    """Fetch update.json and compare versions. Never raises."""
    cur = current_version()
    data = None
    last_err = ""
    if _USE_API:
        try:
            data = json.loads(_api_get("update.json", timeout=timeout).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:120]
    if data is None:
        try:
            r = _get(UPDATE_URL, {"t": str(int(time.time()))}, timeout=timeout)
            r.raise_for_status()
            data = r.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "current": cur, "error": (str(exc) or last_err)[:180]}
    latest = str(data.get("version") or "").strip()
    if not latest:
        return {"ok": False, "current": cur, "error": "В update.json не указана версия"}
    return {
        "ok": True,
        "current": cur,
        "latest": latest,
        "available": _vt(latest) > _vt(cur),
        "notes": str(data.get("notes") or ""),
        "files": data.get("files") or {},
    }


def apply(info: dict, timeout: int = 25) -> dict:
    """Download all files (verified by SHA-256), then atomically replace them."""
    cur = current_version()
    latest = str(info.get("latest") or "").strip()
    files = info.get("files") or {}
    if not latest or not isinstance(files, dict) or not files:
        return {"ok": False, "error": "Пустой манифест обновления"}
    if _vt(latest) <= _vt(cur):
        return {"ok": True, "updated": cur, "up_to_date": True, "files": 0}

    base = _base_url()
    payload: dict[str, bytes] = {}
    for name, meta in files.items():
        rel = Path(str(name))
        if rel.is_absolute() or ".." in rel.parts or str(name).startswith("."):
            return {"ok": False, "error": "Недопустимый путь в обновлении: " + str(name)}
        sha = meta.get("sha256") if isinstance(meta, dict) else str(meta)
        url = (meta.get("url") if isinstance(meta, dict) else None) or (base + str(name))
        data = None
        last_err = ""
        if _USE_API and not (isinstance(meta, dict) and meta.get("url")):
            try:
                data = _api_get(str(name), timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)[:120]
        if data is None:
            try:
                r = _get(url, {"t": str(int(time.time()))}, timeout=timeout)
                r.raise_for_status()
                data = r.content
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"Не скачал {name}: {(str(exc) or last_err)[:120]}"}
        got = hashlib.sha256(data).hexdigest()
        if sha and got != sha:
            return {"ok": False, "error": f"Хэш не совпал для {name} — файл на GitHub ещё обновляется"}
        payload[str(name)] = data

    changed = 0
    for name, data in payload.items():
        dest = APP_DIR / name
        try:
            old = dest.read_bytes() if dest.exists() else None
            if old == data:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".new")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            changed += 1
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"Не записал {name}: {str(exc)[:120]}"}

    try:
        VERSION_FILE.write_text(latest + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "Не записал VERSION: " + str(exc)[:120]}
    return {"ok": True, "updated": latest, "files": changed}
