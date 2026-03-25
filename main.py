"""
Spotify Music Downloader — Backend (FastAPI)
=============================================
REST API + WebSocket для скачивания плейлистов Spotify через YouTube (yt-dlp).
Метаданные плейлиста получаются через spotifyscraper (без API-ключей).
"""

import asyncio
import io
import os
import re
import random
import zipfile
import traceback
from pathlib import Path
from typing import List, Dict, Any
from urllib.request import urlopen

from spotify_scraper import SpotifyClient
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import yt_dlp
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC, ID3NoHeaderError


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


# ─── Утилиты для работы со Spotify (через spotifyscraper) ───────────────────

def fetch_playlist_tracks(playlist_url: str) -> tuple[str, str, str, List[Dict[str, Any]]]:
    """
    Получает все треки из плейлиста Spotify через spotifyscraper.
    Возвращает (playlist_name, playlist_image, playlist_owner, tracks).
    """
    client = SpotifyClient()
    try:
        playlist_data = client.get_playlist_info(playlist_url)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Не удалось получить данные плейлиста Spotify: {e}",
        )
    finally:
        client.close()

    if not playlist_data:
        raise HTTPException(status_code=404, detail="Плейлист не найден.")

    # Название плейлиста
    playlist_name = playlist_data.get("name", "Неизвестный плейлист")

    # Обложка плейлиста
    playlist_image = ""
    images = playlist_data.get("images", [])
    if images:
        # images — список словарей с ключом 'url'
        playlist_image = images[0].get("url", "") if isinstance(images[0], dict) else str(images[0])

    # Владелец
    owner_data = playlist_data.get("owner", {})
    if isinstance(owner_data, dict):
        playlist_owner = owner_data.get("display_name") or owner_data.get("id", "Неизвестный")
    else:
        playlist_owner = str(owner_data) if owner_data else "Неизвестный"

    # Парсим треки
    tracks_raw = playlist_data.get("tracks", [])
    tracks = []

    for i, track in enumerate(tracks_raw):
        if not track:
            continue

        # Название
        title = track.get("name", "Unknown")

        # Артисты
        artists_data = track.get("artists", [])
        if artists_data and isinstance(artists_data, list):
            artist_names = []
            for a in artists_data:
                if isinstance(a, dict):
                    artist_names.append(a.get("name", "Unknown"))
                else:
                    artist_names.append(str(a))
            artist = ", ".join(artist_names)
        else:
            artist = "Unknown"

        # Альбом
        album_data = track.get("album", {})
        if isinstance(album_data, dict):
            album = album_data.get("name", "")
        else:
            album = str(album_data) if album_data else ""

        # Обложка трека (из альбома)
        cover_url = ""
        if isinstance(album_data, dict):
            album_images = album_data.get("images", [])
            if album_images:
                first_img = album_images[0]
                cover_url = first_img.get("url", "") if isinstance(first_img, dict) else str(first_img)

        # ID трека
        track_id = track.get("id") or track.get("uri") or f"track_{i}"

        # Длительность
        duration_ms = track.get("duration_ms", 0)

        tracks.append({
            "id": track_id,
            "title": title,
            "artist": artist,
            "album": album,
            "cover_url": cover_url,
            "duration_ms": duration_ms,
        })

    return playlist_name, playlist_image, playlist_owner, tracks


# ─── Утилиты для скачивания ─────────────────────────────────────────────────

# Путь к файлу с куками YouTube (Netscape-формат)
COOKIES_FILE = Path("cookies.txt")


def sanitize_filename(name: str) -> str:
    """Убирает запрещённые символы из имени файла."""
    return re.sub(r'[<>:"/\\|?*]', '_', name).strip()


def sanitize_search_query(text: str) -> str:
    """Очищает строку от спецсимволов для поиска на YouTube."""
    # Убираем скобки, кавычки, запятые, дефисы и прочие символы
    text = re.sub(r'[()\[\]{}<>"\',;:!@#$%^&*+=|~`/\\]', ' ', text)
    # Схлопываем множественные пробелы
    text = re.sub(r'\s+', ' ', text).strip()
    return text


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

        # Очищаем название и артиста от спецсимволов для поиска
        clean_title = sanitize_search_query(title)
        clean_artist = sanitize_search_query(artist)

        # Основной запрос и запасные варианты
        search_queries = [
            f"{clean_title} {clean_artist}",   # полный запрос
            f"{clean_title} {clean_artist} audio",  # с подсказкой "audio"
            clean_title,                        # только название
        ]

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

        # Если есть cookies.txt — подключаем
        if COOKIES_FILE.exists():
            ydl_opts["cookiefile"] = str(COOKIES_FILE)
            print(f"🍪 Используем куки из {COOKIES_FILE}")
        else:
            print("⚠️  Файл cookies.txt не найден, пробуем скачать анонимно")

        # Скачивание выполняем в отдельном потоке, чтобы не блокировать event loop
        loop = asyncio.get_event_loop()

        def do_download():
            """Пробует скачать трек, перебирая поисковые запросы."""
            last_err = None

            for query in search_queries:
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        print(f"🔍 Поиск: ytsearch1:{query}")
                        info = ydl.extract_info(f"ytsearch1:{query}", download=True)

                        # Проверяем, что yt-dlp нашёл хотя бы один результат
                        if not info:
                            raise RuntimeError("yt-dlp вернул пустой результат")

                        # ytsearch возвращает entries, обычный URL — нет
                        entries = info.get("entries", [info])
                        if not entries or not entries[0]:
                            raise RuntimeError(f"Нет результатов для запроса: {query}")

                    # Проверяем, создался ли итоговый mp3 файл
                    if output_path.exists():
                        print(f"✅ Скачан: {output_path.name}")
                        return  # Успешно!
                    else:
                        raise FileNotFoundError(
                            f"Файл {output_path.name} не создан. Убедитесь, что FFmpeg установлен."
                        )

                except Exception as e:
                    print(f"⚠️  Запрос '{query}' не сработал: {e}")
                    last_err = e
                    continue

            # Все запросы провалились
            raise RuntimeError(
                f"Не удалось скачать трек '{title} - {artist}' ни по одному запросу. "
                f"Последняя ошибка: {last_err}"
            )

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
                cover_data = urlopen(cover_url, timeout=15).read()
                audio.tags.add(APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,  # Обложка (передняя)
                    desc="Cover",
                    data=cover_data,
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
    playlist_name, playlist_image, playlist_owner, tracks = fetch_playlist_tracks(req.url)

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

        # Ограничиваем количество одновременных загрузок (до 3)
        semaphore = asyncio.Semaphore(3)

        async def worker(track_data, i):
            async with semaphore:
                # Случайная задержка перед загрузкой (имитация реального пользователя)
                delay = random.uniform(1, 3)
                await asyncio.sleep(delay)
                await download_track(track_data, websocket, i)

        # Запускаем все задачи параллельно
        tasks = [worker(track, i) for i, track in enumerate(tracks)]
        await asyncio.gather(*tasks)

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
