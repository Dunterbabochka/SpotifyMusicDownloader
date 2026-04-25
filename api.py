"""
api.py — FastAPI-роуты и WebSocket-эндпоинты.
"""

import asyncio
import random
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog

from fastapi import WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
import aiohttp

from config import app
import config
from spotify_utils import fetch_playlist_tracks
from chosic_scraper import fetch_playlist_tracks_chosic
from downloader import download_track, download_by_url


# ─── Pydantic-модели ────────────────────────────────────────────────────────

class PlaylistRequest(BaseModel):
    url: str
    fetch_mode: str = "combo"


class TrackInfo(BaseModel):
    id: str
    title: str
    artist: str
    album: str
    cover_url: str
    duration_ms: int


# ─── REST-эндпоинты ─────────────────────────────────────────────────────────

@app.post("/api/fetch_playlist")
async def api_fetch_playlist(req: PlaylistRequest):
    """Анализирует плейлист Spotify и возвращает список треков."""
    if req.fetch_mode == "spotifyscraper":
        playlist_name, playlist_image, playlist_owner, tracks = fetch_playlist_tracks(req.url)
    elif req.fetch_mode == "chosic":
        playlist_name, playlist_image, playlist_owner, tracks = fetch_playlist_tracks_chosic(req.url)
    else:  # "combo"
        is_single_track = "/track/" in req.url

        if is_single_track:
            # Одиночный трек — Chosic не нужен, SpotifyScraper справляется сам
            playlist_name, playlist_image, playlist_owner, tracks = fetch_playlist_tracks(req.url)
        else:
            # Плейлист — берём метаданные + обложки из SpotifyScraper, треки из Chosic
            spotify_tracks = []
            try:
                playlist_name, playlist_image, playlist_owner, spotify_tracks = fetch_playlist_tracks(req.url)
            except Exception:
                playlist_name, playlist_image, playlist_owner = "Spotify Playlist", "", "Unknown"

            try:
                _, _, _, tracks = fetch_playlist_tracks_chosic(req.url)
            except Exception as e:
                # Если Chosic упал (ChromeDriver и т.д.), используем треки из SpotifyScraper
                print(f"⚠️ Chosic не сработал, используем SpotifyScraper: {e}")
                if spotify_tracks:
                    tracks = spotify_tracks
                else:
                    raise

            # Мержим cover_url и id из SpotifyScraper в треки Chosic (у Chosic нет обложек и ID)
            if spotify_tracks and tracks is not spotify_tracks:
                spotify_map = {}
                for st in spotify_tracks:
                    key = (st["title"].lower().strip(), st["artist"].lower().strip())
                    spotify_map[key] = st
                    title_key = st["title"].lower().strip()
                    if title_key not in spotify_map:
                        spotify_map[title_key] = st

                for t in tracks:
                    st_match = None
                    key = (t["title"].lower().strip(), t["artist"].lower().strip())
                    if key in spotify_map:
                        st_match = spotify_map[key]
                    else:
                        title_key = t["title"].lower().strip()
                        if title_key in spotify_map:
                            st_match = spotify_map[title_key]
                            
                    if st_match:
                        if "chosic_track_" in t.get("id", ""):
                            t["id"] = st_match.get("id", t["id"])
                        if not t.get("cover_url"):
                            t["cover_url"] = st_match.get("cover_url", "")

        # Дообогащаем обложки через OEmbed для всех треков (так как get_playlist_info не отдаёт album.images)
        # Если Spotify ID отсутствует или OEmbed не сработал, используем Deezer API
        async def enrich_covers(track_list):
            sem = asyncio.Semaphore(10)
            async def fetch_cover(session, t):
                if t.get("cover_url"):
                    return
                
                tid = t.get("id", "")
                
                # 1. Пробуем Spotify OEmbed
                if "spotify:track:" in tid or (len(tid) == 22 and tid.isalnum()):
                    url_id = tid if "spotify:track:" in tid else f"spotify:track:{tid}"
                    async with sem:
                        try:
                            async with session.get(f"https://open.spotify.com/oembed?url={url_id}", timeout=10) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    if data.get("thumbnail_url"):
                                        t["cover_url"] = data["thumbnail_url"]
                                        return
                        except Exception:
                            pass

                # 2. Если обложки всё ещё нет (например, это треки Chosic после 100-го), ищем в Deezer API
                async with sem:
                    try:
                        import urllib.parse
                        query = f"{t.get('artist', '')} {t.get('title', '')}".strip()
                        encoded_query = urllib.parse.quote(query)
                        deezer_url = f"https://api.deezer.com/search?q={encoded_query}&limit=1"
                        
                        async with session.get(deezer_url, timeout=10) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                if data.get("data") and len(data["data"]) > 0:
                                    album = data["data"][0].get("album", {})
                                    cover = album.get("cover_xl") or album.get("cover_big") or album.get("cover")
                                    if cover:
                                        t["cover_url"] = cover
                    except Exception as e:
                        print(f"⚠️ Ошибка Deezer fallback для {t.get('title')}: {e}")

            async with aiohttp.ClientSession() as session:
                tasks = [fetch_cover(session, t) for t in track_list]
                await asyncio.gather(*tasks)

        await enrich_covers(tracks)

    return {
        "playlist_name": playlist_name,
        "playlist_image": playlist_image,
        "playlist_owner": playlist_owner,
        "total_tracks": len(tracks),
        "tracks": tracks,
    }


@app.get("/api/download_file/{filename:path}")
async def api_download_file(filename: str):
    """Отдаёт скачанный mp3-файл."""
    file_path = config.DOWNLOADS_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден.")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="audio/mpeg",
    )


@app.post("/api/select_folder")
async def api_select_folder():
    """Вызывает системное окно выбора папки и сохраняет путь."""

    loop = asyncio.get_event_loop()

    def select_dir():
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        folder_path = filedialog.askdirectory(title="Выберите папку для сохранения музыки")
        root.destroy()
        return folder_path

    selected_folder = await loop.run_in_executor(None, select_dir)

    if selected_folder:
        config.DOWNLOADS_DIR = Path(selected_folder)
        config.DOWNLOADS_DIR.mkdir(exist_ok=True, parents=True)
        return {"status": "success", "folder": str(config.DOWNLOADS_DIR)}
    else:
        return {"status": "cancelled", "folder": str(config.DOWNLOADS_DIR)}


# ─── WebSocket ───────────────────────────────────────────────────────────────

@app.websocket("/ws/download")
async def ws_download(websocket: WebSocket):
    """
    WebSocket для скачивания треков.
    Клиент отправляет JSON: { "tracks": [...], "services": [...] }
    Сервер отвечает статусами для каждого трека в реальном времени.
    """
    await websocket.accept()

    try:
        data = await websocket.receive_json()
        tracks = data.get("tracks", [])
        services = data.get("services", ["yt", "sc", "mp3party"])
        use_parachute = data.get("use_parachute", True)

        if not tracks:
            await websocket.send_json({"error": "Список треков пуст."})
            await websocket.close()
            return

        semaphore = asyncio.Semaphore(3)

        async def worker(track_data, i):
            async with semaphore:
                delay = random.uniform(1, 3)
                await asyncio.sleep(delay)
                await download_track(track_data, websocket, i, services, use_parachute)

        tasks = [worker(track, i) for i, track in enumerate(tracks)]
        await asyncio.gather(*tasks)

        await websocket.send_json({"status": "all_done", "total": len(tracks)})

    except WebSocketDisconnect:
        print("🔌 WebSocket отключён клиентом.")
    except Exception as e:
        print(f"❌ Ошибка WebSocket: {e}")
        traceback.print_exc()
        try:
            await websocket.send_json({"error": str(e)})
        except Exception:
            pass


@app.websocket("/ws/parachute")
async def ws_parachute(websocket: WebSocket):
    """
    WebSocket для управления парашют-треками.
    Принимает JSON-сообщения:
      - {"action": "retry", "track": {...}, "services": [...], "custom_artist": "...", "custom_title": "..."}
      - {"action": "download_url", "track": {...}, "url": "..."}
    """
    await websocket.accept()

    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action")
            track = data.get("track")

            if not track:
                await websocket.send_json({"error": "Данные трека отсутствуют."})
                continue

            if action == "retry":
                # Повторный поиск — с возможной подменой artist/title
                custom_artist = data.get("custom_artist", "").strip()
                custom_title = data.get("custom_title", "").strip()
                services = data.get("services", ["yt", "sc", "mp3party"])

                # Создаём модифицированную копию трека
                retry_track = dict(track)
                if custom_artist:
                    retry_track["artist"] = custom_artist
                if custom_title:
                    retry_track["title"] = custom_title

                # Удаляем старый парашют-файл перед повторным поиском
                from utils import sanitize_filename
                old_safe = sanitize_filename(f"{track['artist']} - {track['title']}")
                old_parachute = config.DOWNLOADS_DIR / "парашут" / f"{old_safe}.mp3"
                if old_parachute.exists():
                    old_parachute.unlink(missing_ok=True)
                    print(f"🗑️ Удалён старый парашют-файл: {old_parachute.name}")

                # Скачиваем без парашюта (use_parachute=False)
                await download_track(retry_track, websocket, 0, services, use_parachute=False)

            elif action == "download_url":
                url = data.get("url", "").strip()
                if not url:
                    await websocket.send_json({
                        "track_id": track.get("id"),
                        "status": "error",
                        "progress": 0,
                        "error": "URL не указан.",
                    })
                    continue

                await download_by_url(track, url, websocket)

            else:
                await websocket.send_json({"error": f"Неизвестное действие: {action}"})

    except WebSocketDisconnect:
        print("🔌 Parachute WebSocket отключён клиентом.")
    except Exception as e:
        print(f"❌ Ошибка Parachute WebSocket: {e}")
        traceback.print_exc()
        try:
            await websocket.send_json({"error": str(e)})
        except Exception:
            pass
