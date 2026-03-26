"""
Spotify Music Downloader — Backend (FastAPI)
=============================================
REST API + WebSocket для скачивания плейлистов Spotify через YouTube (yt-dlp).
Метаданные плейлиста получаются через spotifyscraper (без API-ключей).
"""

import asyncio
import difflib
import io
import os
import re
import random
import traceback
import tkinter as tk
from tkinter import filedialog
from pathlib import Path
from typing import List, Dict, Any
from urllib.request import urlopen
from urllib.parse import unquote, urljoin

import aiohttp
from bs4 import BeautifulSoup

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

# Папка для скачанных файлов (по умолчанию: Рабочий стол/SpotifyDownloads)
default_path = os.path.join(os.path.expanduser("~"), "Desktop", "SpotifyDownloads")
DOWNLOADS_DIR = Path(default_path)
DOWNLOADS_DIR.mkdir(exist_ok=True, parents=True)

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
        if "/track/" in playlist_url:
            track_data = client.get_track_info(playlist_url)
            # Create a mock playlist wrapper
            playlist_data = {
                "name": track_data.get("name", "Single Track"),
                "images": track_data.get("album", {}).get("images", []),
                "owner": {"display_name": track_data.get("artists", [{}])[0].get("name", "Unknown") if isinstance(track_data.get("artists"), list) else "Unknown"},
                "tracks": [track_data]
            }
        else:
            playlist_data = client.get_playlist_info(playlist_url)
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Не удалось получить данные Spotify: {e}",
        )
    finally:
        client.close()

    if not playlist_data:
        raise HTTPException(status_code=404, detail="Плейлист или трек не найден.")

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

        # ISRC (International Standard Recording Code)
        external_ids = track.get("external_ids", {})
        isrc = external_ids.get("isrc") if isinstance(external_ids, dict) else None

        # Длительность
        duration_ms = track.get("duration_ms", 0)

        tracks.append({
            "id": track_id,
            "title": title,
            "artist": artist,
            "album": album,
            "cover_url": cover_url,
            "duration_ms": duration_ms,
            "isrc": isrc,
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
    text = re.sub(r'[()\[\]{}<>"\',;:!@#$%^&*+=|~`/\\]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def _parse_duration_str(dur_str: str) -> int:
    """Парсит строку вида '02:15' или '1:02:15' в секунды."""
    parts = dur_str.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        pass
    return 0


async def fallback_download_mp3party(
    artist: str,
    title: str,
    output_path: Path,
    target_duration: float,
    bad_words: list,
) -> bool:
    """
    Шаг 6 (последняя инстанция): Ищет и скачивает трек с mp3party.net.
    Парсит HTML поиска, фильтрует по названию и длительности,
    скачивает mp3 напрямую.
    Возвращает True если файл успешно сохранен, иначе False.
    """
    query = f"{artist} {title}"
    search_url = f"https://mp3party.net/search?q={query.replace(' ', '+')}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    spotify_title_lower = title.lower()

    try:
        async with aiohttp.ClientSession() as session:
            # ── 1. Загружаем страницу поиска ──
            print(f"🌐 [mp3party] Поиск: {search_url}")
            async with session.get(search_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    print(f"[mp3party] ❌ HTTP {resp.status}")
                    return False
                html = await resp.text()

            soup = BeautifulSoup(html, "html.parser")

            # ── 2. Ищем все ссылки на треки ──
            track_links = soup.select("a.track__title")
            if not track_links:
                # Альтернативный селектор
                track_links = soup.select("a[href^='/music/']")

            if not track_links:
                print("[mp3party] ❌ Треки не найдены на странице")
                return False

            print(f"[mp3party] Найдено {len(track_links)} результатов")

            # ── 3. Перебираем кандидатов ──
            for link in track_links[:5]:  # Проверяем топ-5
                link_text = link.get_text(strip=True)
                link_href = link.get("href", "")

                # Извлекаем track_id из href (например /music/11181539)
                match = re.search(r"/music/(\d+)", link_href)
                if not match:
                    continue
                track_id = match.group(1)

                # ── Фильтр: слова-паразиты ──
                link_text_lower = link_text.lower()
                bad_found = False
                for word in bad_words:
                    if word in link_text_lower and word not in spotify_title_lower:
                        print(f"[mp3party] ❌ Отклонено ('{word}'): {link_text}")
                        bad_found = True
                        break
                if bad_found:
                    continue

                # ── Фильтр: схожесть названия (>50%) ──
                expected = f"{artist} {title}".lower()
                sim = difflib.SequenceMatcher(None, link_text_lower, expected).ratio()
                if sim < 0.5:
                    print(f"[mp3party] ❌ Низкая схожесть ({sim:.2f}): {link_text}")
                    continue

                # ── Фильтр: длительность ──
                # Ищем длительность в соседних элементах
                parent = link.find_parent()
                dur_text = ""
                if parent:
                    # Ищем span с длительностью в родительском контейнере
                    dur_span = parent.find("span", class_="track__duration")
                    if dur_span:
                        dur_text = dur_span.get_text(strip=True)
                    else:
                        # Ищем паттерн MM:SS в тексте родителя
                        dur_match = re.search(r"(\d{1,2}:\d{2})", parent.get_text())
                        if dur_match:
                            dur_text = dur_match.group(1)

                if dur_text and target_duration > 0:
                    track_dur = _parse_duration_str(dur_text)
                    if track_dur > 0 and abs(track_dur - target_duration) > 10:
                        print(f"[mp3party] ❌ Длительность не совпадает: {dur_text} ({track_dur}с) vs {target_duration:.0f}с | {link_text}")
                        continue

                print(f"[mp3party] ✅ Кандидат прошёл фильтры: {link_text} (ID: {track_id})")

                # ── 4. Скачиваем mp3 ──
                # Шаг 4.1: Заходим на страницу трека, чтобы инициализировать сессию (mp3party_sess)
                track_url = f"https://mp3party.net/music/{track_id}"
                try:
                    async with session.get(track_url, headers=headers, timeout=15) as _:
                        pass
                except Exception as e:
                    print(f"[mp3party] ⚠️ Ошибка при загрузке страницы трека: {e}")

                # Шаг 4.2: Запрашиваем актуальные ссылки через их внутреннее API
                api_url = "https://mp3party.net/song_permissions/"
                api_headers = {**headers, "Referer": track_url, "X-Requested-With": "XMLHttpRequest"}
                
                urls_to_try = [
                    f"https://dl2.mp3party.net/online/{track_id}.mp3",
                    f"https://dl2.mp3party.net/download/{track_id}"
                ]
                
                try:
                    async with session.post(api_url, headers=api_headers, json={"ids": [track_id]}, timeout=15) as api_resp:
                        if api_resp.status == 200:
                            api_data = await api_resp.json()
                            if isinstance(api_data, dict):
                                cdn_play = api_data.get("cdn_play_url")
                                cdn_dl = api_data.get("cdn_download_url")
                                # Добавляем динамические ссылки в начало списка, если они есть
                                if cdn_play: urls_to_try.insert(0, cdn_play)
                                if cdn_dl: urls_to_try.append(cdn_dl)
                except Exception as e:
                    print(f"[mp3party] ⚠️ Ошибка API song_permissions: {e}")

                # Убираем дубликаты, сохраняя порядок
                urls_to_try = list(dict.fromkeys(urls_to_try))

                # Для самого скачивания сервер требует строгий Referer
                dl_headers = {**headers, "Referer": "https://mp3party.net/"}
                
                data = None
                for url in urls_to_try:
                    try:
                        print(f"[mp3party] ⬇️  Пробую: {url}")
                        async with session.get(url, headers=dl_headers, timeout=aiohttp.ClientTimeout(total=60), allow_redirects=True) as mp3_resp:
                            if mp3_resp.status == 200:
                                chunk = await mp3_resp.read()
                                if len(chunk) > 50000:
                                    data = chunk
                                    print(f"[mp3party] ✅ Получен файл: {len(chunk) // 1024} KB")
                                    break
                                else:
                                    print(f"[mp3party] ⚠️ Слишком маленький ({len(chunk)} байт), пробую следующий URL")
                            else:
                                print(f"[mp3party] ⚠️ HTTP {mp3_resp.status}")
                    except Exception as dl_err:
                        print(f"[mp3party] ⚠️ Ошибка загрузки: {dl_err}")

                # Проверяем, что хотя бы один URL отдал данные
                if not data or len(data) < 50000:
                    print(f"[mp3party] ❌ Не удалось скачать файл (data={len(data) if data else 0} байт)")
                    continue

                # Сохраняем
                with open(output_path, "wb") as f:
                    f.write(data)

                print(f"[mp3party] ✅ Скачан: {output_path.name} ({len(data) // 1024} KB)")
                return True

            print("[mp3party] ❌ Ни один кандидат не прошёл фильтры")
            return False

    except Exception as e:
        print(f"[mp3party] ❌ Ошибка: {e}")
        return False


async def download_track(track: Dict[str, Any], websocket: WebSocket, index: int, services: list):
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
    isrc = track.get("isrc")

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

        # Переводим миллисекунды Spotify в секунды для фильтра длительности
        target_duration = track.get("duration_ms", 0) / 1000

        # ═══ Поисковые запросы (цепочка по ТЗ) ═══
        search_plan = []
        if isrc and "yt" in services:
            # Шаг 1: Точный поиск по ISRC (качаем без строгих фильтров времени и названий)
            search_plan.append((f"ytsearch1:\"{isrc}\"", False))
            
        if "yt" in services:
            search_plan.append((f"ytmsearch3:{clean_artist} - {clean_title}", True))               # Шаг 2: YouTube Music
        
        if "sc" in services:
            search_plan.append((f"scsearch3:{clean_artist} - {clean_title}", True))                # Шаг 3: SoundCloud
            
        if "yt" in services:
            search_plan.append((f"ytsearch3:{clean_artist} - {clean_title} official audio", True)) # Шаг 4: Официальное аудио

        # Бронебойный блэклист: ВСЕ вариации ремиксов, замедлений и ускорений
        bad_words = [
            "slowed", "reverb",
            "sped up", "spedup", "speed up", "speedup",
            "remix", "mashup", "tiktok", "8d",
            "bass boosted", "instrumental", "karaoke",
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

        # ═══ Бронебойный match_filter с логированием ═══
        def match_filter_strict(info_dict):
            """
            Фильтрует видео по трем критериям:
            1. Название: отклоняет slowed/reverb/remix и т.д.
            2. Схожесть > 60% или содержит название/артиста.
            3. Длительность: допуск ±8 секунд от Spotify-трека.
            """
            yt_title_raw = info_dict.get("title") or "Unknown"
            yt_title = yt_title_raw.lower()
            yt_duration = info_dict.get("duration")
            spotify_title_lower = title.lower()

            # ── Проверка 1: Слова-паразиты ──
            for word in bad_words:
                if word in yt_title and word not in spotify_title_lower:
                    msg = f"Отклонено: найдено слово '{word}'"
                    print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}'")
                    return msg

            # ── Проверка 2: Схожесть названия ──
            clean_a_lower = clean_artist.lower()
            clean_t_lower = clean_title.lower()
            
            has_artist = clean_a_lower in yt_title
            has_title = clean_t_lower in yt_title
            
            sim_full = difflib.SequenceMatcher(None, yt_title, f"{clean_a_lower} {clean_t_lower}").ratio()
            sim_title = difflib.SequenceMatcher(None, yt_title, clean_t_lower).ratio()
            max_sim = max(sim_full, sim_title)

            if not (has_artist or has_title) and max_sim < 0.6:
                msg = f"Отклонено: низкая схожесть ({max_sim:.2f})"
                print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}'")
                return msg

            # ── Проверка 3: Длительность (±8 секунд) ──
            if target_duration > 0 and yt_duration:
                diff = abs(yt_duration - target_duration)
                if diff > 8:
                    msg = f"Отклонено: разница во времени {diff:.0f}с"
                    print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}' ({yt_duration:.0f}с), Оригинал ({target_duration:.0f}с)")
                    return msg

            # ── Все проверки пройдены ──
            dur_str = f"{yt_duration:.0f}с" if yt_duration else "?с"
            print(f"[Фильтр] ✅ Принято: '{yt_title_raw}' ({dur_str})")
            return None

        # ═══ Основные настройки yt-dlp ═══
        def get_ydl_opts(use_strict):
            opts = {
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
                "noplaylist": True,
            }
            if use_strict:
                opts["match_filter"] = match_filter_strict
            if COOKIES_FILE.exists():
                opts["cookiefile"] = str(COOKIES_FILE)
            return opts

        if COOKIES_FILE.exists():
            print(f"🍪 Используем куки из {COOKIES_FILE}")
        else:
            print("⚠️  Файл cookies.txt не найден, пробуем скачать анонимно")

        # Скачивание выполняем в отдельном потоке
        loop = asyncio.get_event_loop()

        def do_download():
            last_err = None

            # ═══ ЭТАП 1: Поиск по плану ═══
            for query, use_strict in search_plan:
                try:
                    opts = get_ydl_opts(use_strict)
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        strict_str = "Строгий" if use_strict else "Безусловный (ISRC)"
                        print(f"🔍 Поиск ({strict_str}): {query}")
                        info = ydl.extract_info(query, download=True)

                        if not info:
                            raise RuntimeError("yt-dlp вернул пустой результат")

                        entries = info.get("entries", [info])
                        if not entries or not entries[0]:
                            raise RuntimeError(f"Все результаты отбракованы фильтром: {query}")

                    if output_path.exists():
                        if output_path.stat().st_size < 50000:
                            output_path.unlink(missing_ok=True)
                            raise RuntimeError("Скачанный файл пустой или поврежден (< 50KB)")
                        
                        print(f"✅ Скачан: {output_path.name}")
                        return  # Успешно!
                    else:
                        raise FileNotFoundError(
                            f"Файл {output_path.name} не был создан FFmpeg."
                        )

                except Exception as e:
                    print(f"⚠️  Запрос '{query}' не сработал: {e}")
                    last_err = e
                    if output_path.exists():
                        output_path.unlink(missing_ok=True)
                    continue

            # ═══ ЭТАП 2: Запасной парашют (без фильтра, 1 результат) ═══
            if "yt" in services:
                fallback_query = f"ytsearch1:{clean_artist} {clean_title}"
                try:
                    print(f"🪂 Парашют (без фильтра): {fallback_query}")
                    opts_fallback = get_ydl_opts(use_strict=False)
                    with yt_dlp.YoutubeDL(opts_fallback) as ydl:
                        info = ydl.extract_info(fallback_query, download=True)

                        if not info:
                            raise RuntimeError("Парашют: yt-dlp вернул пустой результат")

                    if output_path.exists():
                        if output_path.stat().st_size < 50000:
                            output_path.unlink(missing_ok=True)
                            raise RuntimeError("Парашют: файл пустой или поврежден (< 50KB)")

                        print(f"✅ Скачан (парашют): {output_path.name}")
                        return  # Успешно через парашют!
                    else:
                        raise FileNotFoundError(f"Парашют: файл {output_path.name} не создан.")

                except Exception as e_fb:
                    print(f"❌ Парашют тоже не сработал: {e_fb}")
                    last_err = e_fb
            
            # Возвращаем ошибку вместо raise — дадим шанс mp3party
            return last_err

        await send_status("downloading", 0)

        # Запускаем скачивание в потоке и периодически отправляем прогресс
        download_task = loop.run_in_executor(None, do_download)

        while not download_task.done():
            await asyncio.sleep(0.5)
            await send_status("downloading", last_progress["value"])

        # Ожидаем завершения — do_download возвращает None (успех) или Exception
        ydl_result = await download_task

        # ═══ ЭТАП 3 (Шаг 6): mp3party.net — последняя инстанция ═══
        if not output_path.exists() and "mp3party" in services:
            print(f"🌐 Все yt-dlp запросы провалились. Пробуем mp3party.net...")
            await send_status("searching", 0)

            mp3party_ok = await fallback_download_mp3party(
                artist=artist,
                title=title,
                output_path=output_path,
                target_duration=target_duration,
                bad_words=bad_words,
            )

            if not mp3party_ok:
                raise RuntimeError(
                    f"Не удалось скачать трек '{title} - {artist}' ни по одному запросу. Последняя ошибка yt-dlp: {ydl_result}"
                )

        # Финальная проверка
        if not output_path.exists():
            raise FileNotFoundError(f"Файл не был создан: {output_path} (возможно не были выбраны сервисы)")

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
        services = data.get("services", ["yt", "sc", "ym", "mp3party"])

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
                await download_track(track_data, websocket, i, services)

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


@app.post("/api/select_folder")
async def api_select_folder():
    """Вызывает системное окно выбора папки и сохраняет путь."""
    global DOWNLOADS_DIR

    # Запускаем Tkinter в отдельном потоке, чтобы не блокировать FastAPI
    loop = asyncio.get_event_loop()

    def select_dir():
        root = tk.Tk()
        root.withdraw()
        # Выдвигаем окно поверх остальных
        root.attributes('-topmost', True)
        folder_path = filedialog.askdirectory(title="Выберите папку для сохранения музыки")
        root.destroy()
        return folder_path

    selected_folder = await loop.run_in_executor(None, select_dir)

    if selected_folder:
        DOWNLOADS_DIR = Path(selected_folder)
        DOWNLOADS_DIR.mkdir(exist_ok=True, parents=True)
        return {"status": "success", "folder": str(DOWNLOADS_DIR)}
    else:
        # Если пользователь отменил выбор, возвращаем текущую папку
        return {"status": "cancelled", "folder": str(DOWNLOADS_DIR)}


# ─── Статические файлы (фронтенд) ──────────────────────────────────────────
# ВАЖНО: монтируем после всех API-роутов, чтобы "/" не перехватывал API-запросы
app.mount("/", StaticFiles(directory="static", html=True), name="static")


# ─── Запуск сервера ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    print("🎵 Spotify Music Downloader запущен!")
    print("   Откройте http://localhost:8000 в браузере.")
    uvicorn.run(app, host="0.0.0.0", port=8000)
