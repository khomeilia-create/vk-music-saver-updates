# -*- coding: utf-8 -*-
"""VK Music Saver — a small local web app for downloading VK tracks.

Run:  .venv\\Scripts\\pythonw.exe app.py      (hidden window + opens the browser)
      .venv\\Scripts\\python.exe app.py       (same, with a console for debugging)
      .venv\\Scripts\\python.exe app.py --login   (re-authenticate)
"""
from __future__ import annotations

import logging
import os
import queue
import requests
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
import time
import webbrowser
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

# When started with pythonw.exe there is no console: send logs to a file.
if sys.stdout is None or sys.stderr is None:
    _log = open(APP_DIR / "server.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

from flask import Flask, Response, jsonify, request, send_file  # noqa: E402
import vk_login  # noqa: E402
import vk_update  # noqa: E402
import vk_web  # noqa: E402

APP_VERSION = vk_update.current_version()
AUTO_UPDATE = os.environ.get("VKSAVER_AUTO_UPDATE", "0" if (APP_DIR / ".venv").exists() else "1") == "1"

HOST = "127.0.0.1"
PORT = int(os.environ.get("VKSAVER_PORT") or 8765)
BASE_URL = f"http://{HOST}:{PORT}"
DOWNLOAD_DIR = Path(os.environ.get("USERPROFILE") or Path.home()) / "Music" / "VK Saver"

VK_TRACK_RE = re.compile(r"(?:vk\.com|vk\.ru)/(?:m/)?(?:audio|music/track/)(-?\d+)_(\d+)")
VK_PLAYLIST_RE = re.compile(
    r"(?:vk\.com|vk\.ru)/(?:m/)?(?:music/)?(?:playlist|album|playlists?)/(-?\d+)_(\d+)(?:_([A-Za-z0-9]+))?"
)
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MAX_TRACKS = 5000

app = Flask(__name__)
app.logger.setLevel(logging.INFO)

# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
TRACKS: dict[str, object] = {}
TRACKS_LOCK = threading.Lock()

DL_QUEUE: "queue.Queue" = queue.Queue()
DL_LOCK = threading.Lock()
DL_STATE = {"busy": False, "total": 0, "done": 0, "current": "", "results": []}

UPDATE_LOCK = threading.Lock()
UPDATE_STATE = {"stage": "idle", "latest": "", "notes": "", "error": "", "checked_at": 0}


def safe_filename(name: str) -> str:
    name = INVALID_FILENAME.sub("", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > 130:
        name = name[:130].rstrip(" .")
    return name or "track"


def _tag_mp3(path: Path, title: str, artist: str) -> None:
    """Embed ID3 title/artist; never fail a download because of tags."""
    try:
        from mutagen.id3 import ID3, TIT2, TPE1

        try:
            tags = ID3(str(path))
        except Exception:
            tags = ID3()
        if title:
            tags.delall("TIT2")
            tags.add(TIT2(encoding=3, text=[title]))
        if artist:
            tags.delall("TPE1")
            tags.add(TPE1(encoding=3, text=[artist]))
        tags.save(str(path))
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("ID3 tags skipped: %s", exc)


def _fetch_to_file(song, dest: Path) -> None:
    url = (song.get("url") or "").strip()
    if not url:
        raise RuntimeError("VK не вернул ссылку на трек (возможно, трек недоступен)")
    if ".m3u8" in url:
        # HLS stream → mp3: optional PyAV helper (desktop install), then ffmpeg.
        try:
            from vkpymusic.utils import download_m3u8_as_mp3_pyav

            download_m3u8_as_mp3_pyav(url, str(dest))
            return
        except Exception as exc:  # noqa: BLE001
            app.logger.info("PyAV HLS failed (%s), trying ffmpeg", exc)
        ff = shutil.which("ffmpeg")
        if not ff:
            raise RuntimeError("VK отдал HLS-поток, а конвертера (PyAV/ffmpeg) нет. Установи ffmpeg или выбери другой трек.")
        proc = subprocess.run(
            [ff, "-y", "-loglevel", "error", "-user_agent", vk_web.UA,
             "-headers", "Referer: https://vk.com/\r\n", "-i", url,
             "-vn", "-acodec", "libmp3lame", "-b:a", "320k", str(dest)],
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0 or not dest.exists():
            raise RuntimeError("ffmpeg не смог собрать HLS: " + (proc.stderr or "")[:200])
        return
    import requests

    with requests.get(url, stream=True, timeout=(20, 180), headers={"User-Agent": vk_web.UA, "Referer": "https://vk.com/"}) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(64 * 1024):
                if chunk:
                    f.write(chunk)


def download_song(song) -> dict:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    title = (song.get("title") or "").strip()
    artist = (song.get("artist") or "").strip()
    base = safe_filename(f"{artist} - {title}" if artist else title)
    final = DOWNLOAD_DIR / (base + ".mp3")
    if final.exists() and final.stat().st_size > 1024:
        return {"status": "exists", "file": final.name, "title": title, "artist": artist}
    tmp = DOWNLOAD_DIR / ("." + base + ".part.mp3")
    try:
        if not song.get("url"):
            fresh = vk_web.by_ids([song.get("id", "")])
            if fresh:
                song = {**song, "url": fresh[0].get("url", "")}
        try:
            _fetch_to_file(song, tmp)
        except Exception:
            # Stream URLs expire; refresh this track by id and retry once.
            fresh = vk_web.by_ids([song.get("id", "")])
            if not fresh or not fresh[0].get("url"):
                raise
            song = {**song, "url": fresh[0].get("url", "")}
            _fetch_to_file(song, tmp)
        if not tmp.exists() or tmp.stat().st_size < 2048:
            raise RuntimeError("файл получился пустым")
        _tag_mp3(tmp, title, artist)
        if final.exists():
            final.unlink()
        os.replace(tmp, final)
        return {"status": "done", "file": final.name, "title": title, "artist": artist}
    except Exception as exc:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return {"status": "error", "title": title, "artist": artist, "error": str(exc)[:300]}


def _worker() -> None:
    while True:
        song = DL_QUEUE.get()
        try:
            with DL_LOCK:
                DL_STATE["current"] = f"{song.get('artist', '')} — {song.get('title', '')}".strip(" —")
            result = download_song(song)
            with DL_LOCK:
                DL_STATE["results"].append(result)
                DL_STATE["done"] += 1
        except Exception as exc:  # noqa: BLE001
            with DL_LOCK:
                DL_STATE["results"].append({"status": "error", "title": "", "artist": "", "error": str(exc)[:300]})
                DL_STATE["done"] += 1
        finally:
            DL_QUEUE.task_done()
            with DL_LOCK:
                if DL_QUEUE.empty() and DL_STATE["done"] >= DL_STATE["total"]:
                    DL_STATE["busy"] = False
                    DL_STATE["current"] = ""


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.get("/")
def index():
    html = (APP_DIR / "ui.html").read_text(encoding="utf-8")
    return Response(html, mimetype="text/html; charset=utf-8")


@app.get("/favicon.ico")
def favicon():
    ico = APP_DIR / "assets" / "icon.ico"
    if ico.exists():
        return send_file(ico)
    return ("", 404)


@app.get("/api/state")
def api_state():
    with UPDATE_LOCK:
        upd = dict(UPDATE_STATE)
    upd.update(auto=AUTO_UPDATE, current=APP_VERSION)
    return jsonify(
        {
            "ok": True,
            "authorized": bool(vk_web.has_session()),
            "version": APP_VERSION,
            "update": upd,
            "downloadDir": str(DOWNLOAD_DIR),
            "downloads": DL_STATE,
        }
    )



# ---------------------------------------------------------------------------
# Friend-friendly login: sign in through the real vk.ru page in Edge/Chrome
# ---------------------------------------------------------------------------
@app.post("/api/web/login/start")
def api_web_login_start():
    if vk_web.has_session():
        return jsonify({"ok": True, "stage": "success", "authorized": True})
    return jsonify(vk_login.start())


@app.get("/api/web/login/status")
def api_web_login_status():
    return jsonify({"ok": True, **vk_login.status()})


@app.post("/api/web/cookie")
def api_web_cookie():
    data = request.get_json(silent=True) or {}
    res = vk_login.import_cookie_header(str(data.get("cookie") or ""))
    return jsonify(res)


@app.post("/api/search")
def api_search():
    if not vk_web.has_session():
        return jsonify({"ok": False, "error": "not_authorized"}), 401
    data = request.get_json(silent=True) or {}
    mode = (data.get("mode") or "auto").strip()
    query = (data.get("query") or "").strip()
    if mode == "auto" and not query:
        return jsonify({"ok": False, "error": "Введите запрос или вставьте ссылку VK."}), 400

    kind = "search"
    title = ""
    try:
        if mode in ("liked", "my"):
            me = vk_web.get_me()
            songs, _total = vk_web.library_tracks(me["id"], limit=MAX_TRACKS)
            kind = "liked"
            title = "Мне нравится"
        elif mode == "recent":
            batch, _total = vk_web.my_tracks(count=100)
            songs = sorted(batch, key=lambda x: x.get("date") or 0, reverse=True)[:50]
            kind = "recent"
            title = "Недавние"
        elif mode == "playlists":
            me = vk_web.get_me()
            raw = vk_web.get_playlists(me["id"])
            pls = [
                {
                    "id": str(p.get("id")),
                    "owner_id": str(p.get("owner_id")),
                    "title": str(p.get("title") or "Плейлист"),
                    "count": int(p.get("count") or 0),
                    "access_key": str(p.get("access_key") or ""),
                }
                for p in raw
                if p.get("id") is not None
            ]
            return jsonify({"ok": True, "kind": "playlists", "title": "Плейлисты", "playlists": pls})
        elif mode == "playlist":
            owner = str(data.get("owner_id") or "")
            pid = str(data.get("playlist_id") or "")
            if not owner or not pid:
                return jsonify({"ok": False, "error": "Не указан плейлист."}), 400
            songs, _total = vk_web.playlist_all(owner, pid, str(data.get("access_key") or ""), limit=MAX_TRACKS)
            kind = "playlist"
            title = str(data.get("title") or "Плейлист")
        else:
            mt = VK_TRACK_RE.search(query)
            mp = VK_PLAYLIST_RE.search(query)
            if mt:
                songs = vk_web.by_ids([f"{mt.group(1)}_{mt.group(2)}"])
                kind = "track"
            elif mp:
                owner, playlist_id, access_key = mp.group(1), int(mp.group(2)), mp.group(3) or ""
                if not access_key:
                    try:
                        access_key = (urllib.parse.parse_qs(urllib.parse.urlparse(query).query).get("access_key") or [""])[0]
                    except Exception:
                        access_key = ""
                songs, _total = vk_web.playlist_all(owner, playlist_id, access_key, limit=MAX_TRACKS)
                kind = "playlist"
                try:
                    meta = vk_web._api(
                        "audio.getPlaylistById",
                        {"owner_id": owner, "playlist_id": playlist_id, "access_key": access_key},
                    )
                    if isinstance(meta, dict) and meta.get("title"):
                        title = str(meta["title"])
                except Exception:
                    pass
            else:
                songs = vk_web.search(query, count=30)
                kind = "search"
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("search failed")
        return jsonify({"ok": False, "error": f"VK: {exc}"})

    tracks = []
    with TRACKS_LOCK:
        TRACKS.clear()
        for song in songs:
            sid = song["id"]
            TRACKS[sid] = song
            tracks.append(
                {
                    "id": sid,
                    "title": song["title"],
                    "artist": song["artist"],
                    "duration": int(song.get("duration") or 0),
                }
            )
    if not tracks:
        return jsonify({"ok": True, "kind": kind, "title": title, "tracks": [], "notice": "Ничего не найдено."})
    return jsonify({"ok": True, "kind": kind, "title": title, "tracks": tracks})


@app.post("/api/download")
def api_download():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    if not isinstance(ids, list):
        return jsonify({"ok": False, "error": "ids must be a list"}), 400
    songs = []
    with TRACKS_LOCK:
        for sid in ids:
            song = TRACKS.get(str(sid))
            if song is not None:
                songs.append(song)
    if not songs:
        return jsonify({"ok": False, "error": "Нет доступных треков — обнови поиск."}), 400
    with DL_LOCK:
        if not DL_STATE["busy"] and DL_QUEUE.empty():
            DL_STATE.update(busy=True, total=0, done=0, current="", results=[])
        for song in songs:
            DL_QUEUE.put(song)
            DL_STATE["total"] += 1
    return jsonify({"ok": True, "queued": len(songs)})


@app.get("/api/status")
def api_status():
    with DL_LOCK:
        snap = {
            "busy": DL_STATE["busy"],
            "total": DL_STATE["total"],
            "done": DL_STATE["done"],
            "current": DL_STATE["current"],
            "results": list(DL_STATE["results"]),
        }
    return jsonify(snap)


@app.post("/api/open")
def api_open():
    try:
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(DOWNLOAD_DIR))  # noqa: S606 - Windows shell open
        return jsonify({"ok": True})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)})


@app.post("/api/quit")
def api_quit():
    threading.Timer(0.4, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Auto-update (GitHub raw manifest): khomeilia-create/vk-music-saver-updates
# ---------------------------------------------------------------------------
def _set_update(**kw):
    with UPDATE_LOCK:
        UPDATE_STATE.update(kw)


def _restart_process() -> None:
    """Spawn a fresh copy of the app (it waits for the port) and exit this process."""
    try:
        subprocess.Popen(
            [sys.executable, str(APP_DIR / "app.py"), "--no-browser", "--restart"],
            cwd=str(APP_DIR),
            close_fds=True,
        )
    except Exception as exc:  # noqa: BLE001
        _set_update(stage="error", error="Не удалось перезапустить: " + str(exc)[:150])
        return
    time.sleep(0.5)
    os._exit(0)


def _update_check_once() -> dict:
    info = vk_update.check()
    with UPDATE_LOCK:
        UPDATE_STATE.update(
            latest=str(info.get("latest") or ""),
            notes=str(info.get("notes") or ""),
            checked_at=time.time(),
            error="" if info.get("ok") else str(info.get("error") or "нет связи с GitHub"),
        )
    if not info.get("ok"):
        _set_update(stage="error")
        return info
    if not info.get("available"):
        _set_update(stage="idle", error="")
        return info
    with DL_LOCK:
        busy = bool(DL_STATE.get("busy"))
    if busy:
        _set_update(stage="pending", error="")
        return info
    _set_update(stage="downloading", error="")
    res = vk_update.apply(info)
    if not res.get("ok"):
        _set_update(stage="error", error=str(res.get("error") or "ошибка обновления")[:220])
        return info
    _set_update(stage="restarting", error="")
    threading.Timer(0.8, _restart_process).start()
    return info


def _auto_update_loop() -> None:
    """Friend build only: check on start, then every 6 hours; apply and restart silently."""
    if not AUTO_UPDATE:
        return
    time.sleep(5)
    delay = 60
    while True:
        try:
            info = vk_update.check()
            with UPDATE_LOCK:
                UPDATE_STATE.update(
                    latest=str(info.get("latest") or ""),
                    notes=str(info.get("notes") or ""),
                    checked_at=time.time(),
                    error="" if info.get("ok") else str(info.get("error") or "нет связи с GitHub"),
                )
            if info.get("ok") and info.get("available"):
                with DL_LOCK:
                    busy = bool(DL_STATE.get("busy"))
                if busy:
                    _set_update(stage="pending", error="")
                    delay = 60
                else:
                    _set_update(stage="downloading", error="")
                    res = vk_update.apply(info)
                    if res.get("ok"):
                        _set_update(stage="restarting", error="")
                        time.sleep(0.9)
                        _restart_process()
                        return
                    _set_update(stage="error", error=str(res.get("error") or "ошибка обновления")[:220])
                    delay = 45
            else:
                _set_update(stage="idle" if info.get("ok") else "error", error="" if info.get("ok") else str(info.get("error") or "нет связи с GitHub"))
                delay = 6 * 3600
        except Exception as exc:  # noqa: BLE001
            _set_update(stage="error", error=str(exc)[:200])
            delay = 1800
        time.sleep(delay)


@app.post("/api/update/apply")
def api_update_apply():
    info = vk_update.check()
    if not info.get("ok"):
        msg = "Не удалось проверить обновления: " + str(info.get("error") or "")[:150]
        _set_update(stage="error", error=msg)
        return jsonify({"ok": False, "error": msg})
    with UPDATE_LOCK:
        UPDATE_STATE.update(
            latest=str(info.get("latest") or ""),
            notes=str(info.get("notes") or ""),
            checked_at=time.time(),
        )
    if not info.get("available"):
        _set_update(stage="idle", error="")
        return jsonify({"ok": True, "up_to_date": True, "version": APP_VERSION})
    with DL_LOCK:
        busy = bool(DL_STATE.get("busy"))
    if busy:
        return jsonify({"ok": False, "error": "Сейчас идёт скачивание — обновление установится после него (нажми «Проверить обновления» ещё раз)."})
    _set_update(stage="downloading", error="")
    res = vk_update.apply(info)
    if not res.get("ok"):
        _set_update(stage="error", error=str(res.get("error") or "")[:220])
        return jsonify({"ok": False, "error": res.get("error") or "ошибка обновления"})
    _set_update(stage="restarting", error="")
    threading.Timer(0.8, _restart_process).start()
    return jsonify({"ok": True, "updated": res.get("updated"), "restarting": True})


@app.get("/api/update/status")
def api_update_status():
    with UPDATE_LOCK:
        st = dict(UPDATE_STATE)
    st.update(auto=AUTO_UPDATE, current=APP_VERSION)
    return jsonify({"ok": True, "version": APP_VERSION, "update": st})


# ----------------------------------------------------------------------------
# Startup
# ----------------------------------------------------------------------------
def _port_open() -> bool:
    s = socket.socket()
    s.settimeout(0.35)
    try:
        return s.connect_ex((HOST, PORT)) == 0
    finally:
        s.close()


def main() -> int:
    if "--login" in sys.argv:
        print("Вход теперь через кнопку «Войти через VK» на странице приложения.")
        return 1
    if "--restart" in sys.argv:
        # the previous process is still exiting and releasing the port
        for _ in range(60):
            if not _port_open():
                break
            time.sleep(0.2)
    if _port_open():
        if "--no-browser" not in sys.argv:
            webbrowser.open(BASE_URL)
        return 0
    threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_auto_update_loop, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(BASE_URL)).start()
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
