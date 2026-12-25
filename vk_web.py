"""VK web-client access using the user's vk.com browser session (cookies).

Since September 2026 VK no longer gives audio.* access to third-party app
tokens (Kate Mobile, VK Desktop, etc.).  The working way is the vk.com web
client: exchange the browser cookies (``p`` + ``remixsid``) for a short-lived
web token via ``login.vk.ru/?act=web_token`` and call the audio API as the web
client (``api.vk.ru``, v=5.282, client_id=6287487).

Cookies are captured from Yandex Browser over the DevTools protocol and stored
in ``%LOCALAPPDATA%\\VKMusicSaver\\vk_cookies.json``.  They are never logged or
sent anywhere except to vk.ru / api.vk.ru.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import requests

_DATA_ROOT = os.environ.get("VKSAVER_DATA_DIR")
DATA_DIR = Path(_DATA_ROOT) if _DATA_ROOT else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VKMusicSaver"
COOKIES_FILE = DATA_DIR / "vk_cookies.json"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:153.0) Gecko/20100101 Firefox/153.0"
APP_ID = "6287487"
API_BASE = "https://api.vk.ru/method/"
TOKEN_URL = "https://login.vk.ru/?act=web_token"
VERSION = "5.282"

_TOKEN_LOCK = threading.Lock()
_TOKEN = {"value": "", "expires": 0.0, "user_id": 0}


class VKWebError(RuntimeError):
    """VK web-client error with a user-readable message."""


def load_cookies() -> list[dict]:
    try:
        data = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    return data if isinstance(data, list) else []


def has_session() -> bool:
    names = {str(c.get("name") or "") for c in load_cookies()}
    return ("remixsid" in names or "remixnsid" in names) and "p" in names


def save_cookies(records: list[dict]) -> None:
    """Atomically store CDP-style cookie records (name, value, domain, path, secure, httpOnly, expires)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = COOKIES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, COOKIES_FILE)
    with _TOKEN_LOCK:
        _TOKEN.update(value="", expires=0.0, user_id=0)


def _make_session() -> requests.Session:
    s = requests.Session()
    for c in load_cookies():
        try:
            s.cookies.set(
                c["name"],
                c["value"],
                domain=str(c.get("domain") or ""),
                path=str(c.get("path") or "/"),
                secure=bool(c.get("secure", True)),
            )
        except Exception:
            pass
    s.headers.update({"User-Agent": UA, "Origin": "https://vk.ru", "Referer": "https://vk.ru/"})
    return s


def refresh_token(force: bool = False) -> dict:
    """Mint (or reuse) a web-client access token from the saved cookies (~15 min TTL)."""
    with _TOKEN_LOCK:
        if not force and _TOKEN["value"] and _TOKEN["expires"] - time.time() > 90:
            return dict(_TOKEN)
        if not has_session():
            raise VKWebError("Нет сохранённой сессии vk.com. Войди в vk.com в браузере и обнови сессию.")
        s = _make_session()
        try:
            r = s.post(
                TOKEN_URL,
                data={"version": "1", "app_id": APP_ID},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=25,
            )
            j = r.json()
        except Exception as exc:  # noqa: BLE001
            raise VKWebError(f"VK не ответил на запрос веб-токена: {exc}") from exc
        d = j.get("data") if isinstance(j, dict) else None
        if not isinstance(d, dict) or not d.get("access_token"):
            info = j.get("error_info") if isinstance(j, dict) else None
            raise VKWebError(f"VK не выдал веб-токен ({info or 'сессия истекла?'}). Войди в vk.com заново.")
        _TOKEN.update(
            value=str(d["access_token"]),
            expires=float(d.get("expires") or (time.time() + 900)),
            user_id=int(d.get("user_id") or 0),
        )
        return dict(_TOKEN)


def _api(method: str, params: dict | None = None, _retry: bool = True):
    tok = refresh_token()
    try:
        r = requests.post(
            API_BASE + method,
            params={"v": VERSION, "access_token": tok["value"], "lang": "ru", "client_id": APP_ID},
            data={k: str(v) for k, v in (params or {}).items() if v is not None},
            headers={"User-Agent": UA},
            timeout=30,
        )
        j = r.json()
    except Exception as exc:  # noqa: BLE001
        raise VKWebError(f"VK API {method}: {exc}") from exc
    err = j.get("error") if isinstance(j, dict) else None
    if isinstance(err, dict):
        code = int(err.get("error_code") or 0)
        msg = str(err.get("error_msg") or "ошибка VK")
        if _retry and code in (5, 6):  # auth failed → token expired, mint a new one once
            refresh_token(force=True)
            return _api(method, params, _retry=False)
        raise VKWebError(f"VK API {method}: {msg} (код {code})")
    return j.get("response")


def _track(item: dict) -> dict:
    owner = item.get("owner_id")
    tid = item.get("id") if item.get("id") is not None else item.get("track_id")
    return {
        "id": f"{owner}_{tid}",
        "track_id": str(tid),
        "owner_id": int(owner),
        "title": str(item.get("title") or ""),
        "artist": str(item.get("artist") or ""),
        "duration": int(item.get("duration") or 0),
        "date": int(item.get("date") or 0),
        "url": str(item.get("url") or ""),
        "access_key": str(item.get("access_key") or ""),
        "album": item.get("album") or {},
        "thumb": item.get("thumb") or {},
    }


def _items(resp) -> list[dict]:
    if isinstance(resp, list):
        items = resp
    elif isinstance(resp, dict):
        items = resp.get("items") or resp.get("audios") or []
    else:
        items = []
    return [_track(x) for x in items if isinstance(x, dict)]


def get_me() -> dict:
    resp = _api("users.get", {})
    if isinstance(resp, list) and resp:
        u = resp[0]
        return {"id": int(u.get("id") or 0), "first_name": u.get("first_name") or "", "last_name": u.get("last_name") or ""}
    return {"id": refresh_token().get("user_id") or 0, "first_name": "", "last_name": ""}


def search(query: str, count: int = 30) -> list[dict]:
    return _items(_api("audio.search", {"q": query, "count": count}))


def my_tracks(count: int = 200, offset: int = 0, owner_id: int | None = None) -> tuple[list[dict], int]:
    params = {"count": count, "offset": offset}
    if owner_id:
        params["owner_id"] = owner_id
    resp = _api("audio.get", params)
    total = int((resp or {}).get("count") or 0) if isinstance(resp, dict) else 0
    return _items(resp), total


def library_tracks(owner_id: int | None = None, limit: int = 5000) -> tuple[list[dict], int]:
    """The whole «Мне нравится» / «Моя музыка» library: every page of audio.get."""
    if not owner_id:
        owner_id = refresh_token().get("user_id") or get_me().get("id")
    songs: list[dict] = []
    total = 0
    offset = 0
    while offset < limit:
        resp = _api("audio.get", {"owner_id": owner_id, "count": 200, "offset": offset})
        items = (resp or {}).get("items") or []
        total = int((resp or {}).get("count") or 0)
        songs.extend(items)
        if len(items) < 200 or (total and len(songs) >= total):
            break
        offset += 200
    return _items(songs), total


def get_playlists(owner_id: int | None = None, count: int = 100) -> list[dict]:
    """All user playlists (the «Плейлисты» block of «Моя музыка»)."""
    if not owner_id:
        owner_id = refresh_token().get("user_id") or get_me().get("id")
    items: list[dict] = []
    offset = 0
    while offset < 1000:
        resp = _api("audio.getPlaylists", {"owner_id": owner_id, "count": count, "offset": offset})
        batch = (resp or {}).get("items") or []
        items.extend(batch)
        if len(batch) < count:
            break
        offset += count
    return items


def playlist_all(owner_id, playlist_id, access_key: str = "", limit: int = 5000) -> tuple[list[dict], int]:
    """Every track of a playlist (paged audio.get with album_id/access_key)."""
    songs: list[dict] = []
    total = 0
    offset = 0
    while offset < limit:
        resp = _api(
            "audio.get",
            {"owner_id": owner_id, "album_id": playlist_id, "access_key": access_key, "count": 100, "offset": offset},
        )
        items = (resp or {}).get("items") or []
        total = int((resp or {}).get("count") or 0)
        songs.extend(items)
        if len(items) < 100 or (total and len(songs) >= total):
            break
        offset += 100
    return _items(songs), total


def playlist(owner_id: int | str, playlist_id: int | str, access_key: str = "", count: int = 100, offset: int = 0):
    params = {"owner_id": owner_id, "album_id": playlist_id, "count": count, "offset": offset}
    if access_key:
        params["access_key"] = access_key
    resp = _api("audio.get", params)
    total = int((resp or {}).get("count") or 0) if isinstance(resp, dict) else 0
    return _items(resp), total


def by_ids(ids: list[str]) -> list[dict]:
    if not ids:
        return []
    return _items(_api("audio.getById", {"audios": ",".join(ids)}))
