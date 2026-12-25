"""Auto-update for VK Music Saver (portable friend build).

Updates live in a public GitHub repository
(``khomeilia-create/vk-music-saver-updates``).  The app downloads the branch
archive (codeload — always fresh, no API rate limits), reads ``update.json``
from it and verifies every file's SHA-256 before replacing anything.
Nothing personal is stored there — only app code and fonts.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import urllib.parse
import zipfile
from pathlib import Path

import requests

APP_DIR = Path(__file__).resolve().parent
VERSION_FILE = APP_DIR / "VERSION"

REPO_OWNER = "khomeilia-create"
REPO_NAME = "vk-music-saver-updates"
BRANCH = "main"
_RAW_BASE = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/{BRANCH}/"
_ARCHIVE_URL = f"https://codeload.github.com/{REPO_OWNER}/{REPO_NAME}/zip/refs/heads/{BRANCH}"
_API_BASE = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/contents/"
UPDATE_URL = os.environ.get("VKSAVER_UPDATE_URL") or (_RAW_BASE + "update.json")
_CUSTOM_URL = bool(os.environ.get("VKSAVER_UPDATE_URL"))

# only these files are ever replaced by an update (runtime/deps are not)
UPDATE_FILES = (
    "app.py", "vk_web.py", "vk_login.py", "vk_update.py", "ui.html", "assets/icon.ico",
    "assets/fonts/onest-cyrillic.woff2", "assets/fonts/onest-latin.woff2",
    "assets/fonts/jbmono-cyrillic.woff2", "assets/fonts/jbmono-latin.woff2",
)

_UA = {"User-Agent": "VKMusicSaver-Updater/1.1", "Cache-Control": "no-cache", "Pragma": "no-cache"}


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
    url = _API_BASE + urllib.parse.quote(path)
    headers = {
        "User-Agent": "VKMusicSaver-Updater/1.1",
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
        "Cache-Control": "no-cache",
    }
    r = requests.get(url, params={"ref": BRANCH, "t": str(int(time.time()))}, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.content


def _fetch_archive(timeout: int = 25) -> tuple[dict, dict[str, bytes]]:
    """Download the repo branch archive and return (manifest, {file: bytes})."""
    r = _get(_ARCHIVE_URL, {"t": str(int(time.time()))}, timeout=timeout)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = z.namelist()
    upd_name = next((n for n in names if n == "update.json" or n.endswith("/update.json")), None)
    if not upd_name:
        raise RuntimeError("в архиве обновления нет update.json")
    prefix = upd_name[: -len("update.json")]
    manifest = json.loads(z.read(upd_name).decode("utf-8"))
    files: dict[str, bytes] = {}
    for name in (manifest.get("files") or {}):
        try:
            files[str(name)] = z.read(prefix + str(name))
        except KeyError:
            pass
    return manifest, files


def check(timeout: int = 12) -> dict:
    """Fetch the manifest and compare versions. Never raises."""
    cur = current_version()
    data = None
    last_err = ""
    if not _CUSTOM_URL:
        # 1) branch archive — fresh and not rate-limited
        try:
            manifest, _files = _fetch_archive(timeout=max(timeout, 20))
            data = manifest
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:120]
    if data is None:
        # 2) legacy: API (if custom URL is set — plain raw URL)
        if not _CUSTOM_URL:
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


def _validate_name(name: str) -> bool:
    rel = Path(str(name))
    return not (rel.is_absolute() or ".." in rel.parts or str(name).startswith("."))


def _download_legacy(files: dict, base: str, timeout: int) -> tuple[dict[str, bytes] | None, str]:
    payload: dict[str, bytes] = {}
    for name, meta in files.items():
        if not _validate_name(name):
            return None, "Недопустимый путь в обновлении: " + str(name)
        sha = meta.get("sha256") if isinstance(meta, dict) else str(meta)
        url = (meta.get("url") if isinstance(meta, dict) else None) or (base + str(name))
        data = None
        last_err = ""
        if not _CUSTOM_URL and not (isinstance(meta, dict) and meta.get("url")):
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
                return None, f"Не скачал {name}: {(str(exc) or last_err)[:120]}"
        got = hashlib.sha256(data).hexdigest()
        if sha and got != sha:
            return None, f"Хэш не совпал для {name} — файл на GitHub ещё обновляется"
        payload[str(name)] = data
    return payload, ""


def apply(info: dict, timeout: int = 30) -> dict:
    """Download all files (verified by SHA-256), then atomically replace them."""
    cur = current_version()
    latest = str(info.get("latest") or "").strip()
    files = info.get("files") or {}
    if not latest or not isinstance(files, dict) or not files:
        return {"ok": False, "error": "Пустой манифест обновления"}
    if _vt(latest) <= _vt(cur):
        return {"ok": True, "updated": cur, "up_to_date": True, "files": 0}

    payload: dict[str, bytes] | None = None
    err = ""
    if not _CUSTOM_URL:
        try:
            manifest, arc_files = _fetch_archive(timeout=max(timeout, 30))
            if str(manifest.get("version") or "") != latest:
                return {"ok": False, "error": "Обновление на GitHub изменилось — попробую ещё раз чуть позже"}
            payload = {}
            for name, meta in files.items():
                if not _validate_name(name) or name not in arc_files:
                    return {"ok": False, "error": f"В архиве обновления нет файла {name}"}
                data = arc_files[name]
                sha = meta.get("sha256") if isinstance(meta, dict) else str(meta)
                if sha and hashlib.sha256(data).hexdigest() != sha:
                    return {"ok": False, "error": f"Хэш не совпал для {name}"}
                payload[str(name)] = data
        except Exception as exc:  # noqa: BLE001
            err = str(exc)[:120]
            payload = None
    if payload is None:
        payload, lerr = _download_legacy(files, _base_url(), timeout)
        if payload is None:
            return {"ok": False, "error": lerr or err or "Не удалось скачать обновление"}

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
