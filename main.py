"""
Spotify Music Downloader — Backend (FastAPI)
=============================================
REST API + WebSocket для скачивания плейлистов Spotify через YouTube (yt-dlp).
"""

import asyncio
import io
import json
import os
import re
import zipfile
import tempfile
import traceback
from pathlib import Path
from typing import List, Dict, Any

import requests
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import yt_dlp
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC, ID3NoHeaderError

# ─── Загрузка переменных окружения ───────────────────────────────────────────
load_dotenv()

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")

if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
    print("⚠️  ВНИМАНИЕ: SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET не заданы в .env!")
    print("   Скопируйте .env.example в .env и вставьте свои ключи.")

# ─── Инициализация FastAPI ───────────────────────────────────────────────────
app = FastAPI(title="Spotify Music Downloader", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Папка для скачанных файлов
DOWNLOADS_DIR = Path("downloads")
DOWNLOADS_DIR.mkdir(exist_ok=True)

# ─── Pydantic-модели ────────────────────────────────────────────────────────

class PlaylistRequest(BaseModel):
    url: str


class TrackInfo(BaseModel):
    id: str
    title: str
    artist: str
    album: str
    cover_url: str
    duration_ms: int


# ─── Утилиты для работы со Spotify ──────────────────────────────────────────

def get_spotify_client() -> spotipy.Spotify:
    """Создаёт клиент Spotify API с авторизацией client_credentials."""
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        raise HTTPException(
            status_code=500,
            detail="Ключи Spotify API не настроены. Проверьте файл .env"
        )
    auth_manager = SpotifyClientCredentials(
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
    )
    return spotipy.Spotify(auth_manager=auth_manager)


def extract_playlist_id(url: str) -> str:
    """Извлекает ID плейлиста из URL Spotify."""
    # Поддержка разных форматов URL:
    # https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M
    # https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=...
    # spotify:playlist:37i9dQZF1DXcBWIGoYBM5M
    patterns = [
        r"spotify\.com/playlist/([a-zA-Z0-9]+)",
        r"spotify:playlist:([a-zA-Z0-9]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    raise HTTPException(
        status_code=400,
        detail="Невалидный URL плейлиста Spotify. Пример: https://open.spotify.com/playlist/..."
    )


def fetch_playlist_tracks(playlist_id: str) -> tuple[str, str, str, List[Dict[str, Any]]]:
    """Получает все треки из плейлиста Spotify (с пагинацией)."""
    sp = get_spotify_client()

    try:
        # Получаем информацию о плейлисте
        playlist = sp.playlist(playlist_id)
    except spotipy.exceptions.SpotifyException as e:
        if e.http_status == 404:
            raise HTTPException(status_code=404, detail="Плейлист не найден.")
        raise HTTPException(status_code=400, detail=f"Ошибка Spotify API: {e.msg}")

    playlist_name = playlist.get("name", "Неизвестный плейлист")
    playlist_image = ""
    if playlist.get("images"):
        playlist_image = playlist["images"][0]["url"]
    playlist_owner = playlist.get("owner", {}).get("display_name", "Неизвестный")

    tracks = []
    results = playlist["tracks"]

    while True:
        for item in results["items"]:
            track = item.get("track")
            if not track or not track.get("id"):
                continue  # Пропускаем локальные файлы и подкасты

            # Берём наилучшую обложку альбома
            cover_url = ""
            album_images = track.get("album", {}).get("images", [])
            if album_images:
                cover_url = album_images[0]["url"]

            # Собираем имена всех артистов
            artists = ", ".join(
                artist["name"] for artist in track.get("artists", [])
            )

            tracks.append({
                "id": track["id"],
                "title": track["name"],
                "artist": artists,
                "album": track.get("album", {}).get("name", ""),
                "cover_url": cover_url,
                "duration_ms": track.get("duration_ms", 0),
            })

        # Пагинация — если есть ещё страницы
        if results["next"]:
            results = sp.next(results)
        else:
            break

    return playlist_name, playlist_image, playlist_owner, tracks


# ─── Утилиты для скачивания ─────────────────────────────────────────────────

def sanitize_filename(name: str) -> str:
    """Убирает запрещённые символы из имени файла."""
    return re.sub(r'[<>:"/\\|?*]', '_', name).strip()


async def download_track(track: Dict[str, Any], websocket: WebSocket, index: int):
    """
    Скачивает один трек с YouTube через yt-dlp,
    прописывает ID3-теги и обложку из Spotify.
    Отправляет прогресс по WebSocket.
    """
    track_id = track["id"]
    title = track["title"]
    artist = track["artist"]
    album = track["album"]
    cover_url = track["cover_url"]

    safe_name = sanitize_filename(f"{artist} - {title}")
    output_path = DOWNLOADS_DIR / f"{safe_name}.mp3"

    async def send_status(status: str, progress: float = 0, error: str = ""):
        """Отправляет JSON-статус по WebSocket."""
        try:
            await websocket.send_json({
                "track_id": track_id,
                "index": index,
                "status": status,
                "progress": progress,
                "filename": f"{safe_name}.mp3",
                "error": error,
            })
        except Exception:
            pass  # Если соединение закрыто — просто игнорируем

    try:
        # 1. Поиск на YouTube
        await send_status("searching")

        search_query = f"{title} - {artist} audio"

        # progress_hook для отслеживания скачивания
        last_progress = {"value": 0}

        def progress_hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                if total > 0:
                    pct = round((downloaded / total) * 100, 1)
                    last_progress["value"] = pct

        ydl_opts = {
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }],
            "outtmpl": str(DOWNLOADS_DIR / f"{safe_name}.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [progress_hook],
            "default_search": "ytsearch",
            "noplaylist": True,
        }

        # Скачивание выполняем в отдельном потоке, чтобы не блокировать event loop
        loop = asyncio.get_event_loop()

        def do_download():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([f"ytsearch:{search_query}"])

        await send_status("downloading", 0)

        # Запускаем скачивание в потоке и периодически отправляем прогресс
        download_task = loop.run_in_executor(None, do_download)

        while not download_task.done():
            await asyncio.sleep(0.5)
            await send_status("downloading", last_progress["value"])

        # Ожидаем завершения и проверяем на ошибки
        await download_task

        # Проверяем, что файл создан
        if not output_path.exists():
            raise FileNotFoundError(f"Файл не был создан: {output_path}")

        # 2. Тегирование — запись метаданных ID3
        await send_status("tagging", 100)

        try:
            audio = MP3(str(output_path), ID3=ID3)
        except ID3NoHeaderError:
            audio = MP3(str(output_path))
            audio.add_tags()

        audio.tags.add(TIT2(encoding=3, text=title))      # Название
        audio.tags.add(TPE1(encoding=3, text=artist))      # Артист
        audio.tags.add(TALB(encoding=3, text=album))       # Альбом

        # 3. Вшиваем обложку из Spotify
        if cover_url:
            try:
                cover_response = requests.get(cover_url, timeout=15)
                if cover_response.status_code == 200:
                    audio.tags.add(APIC(
                        encoding=3,
                        mime="image/jpeg",
                        type=3,  # Обложка (передняя)
                        desc="Cover",
                        data=cover_response.content,
                    ))
            except Exception:
                pass  # Если не удалось скачать обложку — не критично

        audio.save()

        await send_status("done", 100)

    except Exception as e:
        error_msg = str(e)
        print(f"❌ Ошибка при скачивании '{title} - {artist}': {error_msg}")
        traceback.print_exc()
        await send_status("error", 0, error=error_msg)


# ─── Эндпоинты API ──────────────────────────────────────────────────────────

@app.post("/api/fetch_playlist")
async def api_fetch_playlist(req: PlaylistRequest):
    """Анализирует плейлист Spotify и возвращает список треков."""
    playlist_id = extract_playlist_id(req.url)
    playlist_name, playlist_image, playlist_owner, tracks = fetch_playlist_tracks(playlist_id)

    return {
        "playlist_name": playlist_name,
        "playlist_image": playlist_image,
        "playlist_owner": playlist_owner,
        "total_tracks": len(tracks),
        "tracks": tracks,
    }


@app.websocket("/ws/download")
async def ws_download(websocket: WebSocket):
    """
    WebSocket для скачивания треков.
    Клиент отправляет JSON: { "tracks": [...] }
    Сервер отвечает статусами для каждого трека в реальном времени.
    """
    await websocket.accept()

    try:
        # Получаем список треков от клиента
        data = await websocket.receive_json()
        tracks = data.get("tracks", [])

        if not tracks:
            await websocket.send_json({"error": "Список треков пуст."})
            await websocket.close()
            return

        # Скачиваем треки последовательно (чтобы не перегружать YouTube)
        for i, track in enumerate(tracks):
            await download_track(track, websocket, i)

        # Сигнал о завершении всех скачиваний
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


@app.get("/api/download_file/{filename}")
async def api_download_file(filename: str):
    """Отдаёт скачанный mp3-файл."""
    file_path = DOWNLOADS_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Файл не найден.")
    return FileResponse(
        path=str(file_path),
        filename=filename,
        media_type="audio/mpeg",
    )


@app.get("/api/download_all")
async def api_download_all():
    """Создаёт ZIP-архив со всеми скачанными mp3 и отдаёт его."""
    mp3_files = list(DOWNLOADS_DIR.glob("*.mp3"))
    if not mp3_files:
        raise HTTPException(status_code=404, detail="Нет скачанных файлов.")

    # Создаём ZIP в памяти
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for mp3_file in mp3_files:
            zf.write(mp3_file, mp3_file.name)

    zip_buffer.seek(0)

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=spotify_downloads.zip"},
    )


# ─── Статические файлы (фронтенд) ──────────────────────────────────────────
# ВАЖНО: монтируем после всех API-роутов, чтобы "/" не перехватывал API-запросы
app.mount("/", StaticFiles(directory="static", html=True), name="static")


# ─── Запуск сервера ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    print("🎵 Spotify Music Downloader запущен!")
    print("   Откройте http://localhost:8000 в браузере.")
    uvicorn.run(app, host="0.0.0.0", port=8000)
