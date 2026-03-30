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

from config import app
import config
from spotify_utils import fetch_playlist_tracks
from chosic_scraper import fetch_playlist_tracks_chosic
from downloader import download_track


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
        try:
            # Получаем метаданные (название, обложка) быстрым клиентом
            playlist_name, playlist_image, playlist_owner, _ = fetch_playlist_tracks(req.url)
        except Exception:
            playlist_name, playlist_image, playlist_owner = "Spotify Playlist", "", "Unknown"
            
        # Получаем полный список треков через Chosic
        _, _, _, tracks = fetch_playlist_tracks_chosic(req.url)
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
