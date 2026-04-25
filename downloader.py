"""
downloader.py — Логика скачивания трека: поиск на YT/SC, теги ID3, обложка.
"""

import asyncio
import difflib
import re
import traceback
from pathlib import Path
from typing import Dict, Any
from urllib.request import urlopen

import yt_dlp
from fastapi import WebSocket
from mutagen.mp3 import MP3
from mutagen.mp3 import HeaderNotFoundError
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC, ID3NoHeaderError

import config
from utils import sanitize_filename, sanitize_search_query
from mp3party import fallback_download_mp3party, fast_download


def _fix_spotify_cover_url(url: str) -> str:
    """Исправляет нерабочие Spotify CDN URL на рабочий домен i.scdn.co."""
    if not url:
        return url
    # image-cdn-fa.spotifycdn.com/image/... → i.scdn.co/image/...
    url = re.sub(
        r'https?://image-cdn-[a-z]+\.spotifycdn\.com/',
        'https://i.scdn.co/',
        url,
    )
    return url


def _download_cover(url: str) -> bytes | None:
    """Скачивает обложку, возвращает байты JPEG/PNG или None."""
    url = _fix_spotify_cover_url(url)
    if not url:
        return None
    print(f"🖼️ Скачиваем обложку: {url[:100]}")
    try:
        data = urlopen(url, timeout=15).read()
    except Exception as e:
        print(f"⚠️ Не удалось скачать обложку: {e}")
        return None
    # Валидация: JPEG начинается с FF D8, PNG с 89 50 4E 47
    if data[:2] == b'\xff\xd8' or data[:4] == b'\x89PNG':
        print(f"✅ Обложка загружена ({len(data) // 1024} KB)")
        return data
    print(f"⚠️ Скачанные данные не являются изображением ({len(data)} байт, начало: {data[:20]})")
    return None


async def download_track(track: Dict[str, Any], websocket: WebSocket, index: int, services: list, use_parachute: bool = False):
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
    output_path = config.DOWNLOADS_DIR / f"{safe_name}.mp3"

    is_parachute_used = False

    async def send_status(status: str, progress: float = 0, error: str = "", is_parachute: bool = False):
        """Отправляет JSON-статус по WebSocket."""
        try:
            await websocket.send_json({
                "track_id": track_id,
                "index": index,
                "status": status,
                "progress": progress,
                "filename": f"парашут/{safe_name}.mp3" if is_parachute else f"{safe_name}.mp3",
                "error": error,
                "is_parachute": is_parachute,
            })
        except Exception:
            pass

    try:
        await send_status("searching")

        clean_title = sanitize_search_query(title)
        clean_artist = sanitize_search_query(artist)
        target_duration = track.get("duration_ms", 0) / 1000

        # ═══ Определяем первого артиста для фоллбэков ═══
        primary_artist = sanitize_search_query(artist.split(',')[0].strip())
        has_multiple_artists = ',' in artist

        # ═══ Поисковые запросы (цепочка - Часть 1: YouTube) ═══
        search_plan_yt = []
        if isrc and "yt" in services:
            search_plan_yt.append((f'ytsearch1:"{isrc}"', False))
        if "yt" in services:
            search_plan_yt.append((f"ytsearch3:{clean_artist} - {clean_title} topic", True))
            search_plan_yt.append((f"ytsearch3:{clean_artist} - {clean_title} official audio", True))
            # Фоллбэк: поиск только по основному артисту (для мульти-артист треков)
            if has_multiple_artists:
                search_plan_yt.append((f"ytsearch3:{primary_artist} - {clean_title}", True))

        # ═══ Поисковые запросы (цепочка - Часть 2: SoundCloud) ═══
        search_plan_sc = []
        if "sc" in services:
            search_plan_sc.append((f"scsearch5:{clean_artist} - {clean_title}", True))
            # Фоллбэк: поиск только по основному артисту
            if has_multiple_artists:
                search_plan_sc.append((f"scsearch5:{primary_artist} - {clean_title}", True))

        bad_words = [
            "slowed", "reverb",
            "sped up", "spedup", "speed up", "speedup",
            "remix", "mashup", "tiktok", "8d",
            "bass boosted", "instrumental", "karaoke",
            "type beat", "remake", "tutorial", "how", "was made", "vocals",
        ]

        last_progress = {"value": 0}

        def progress_hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                if total > 0:
                    pct = round((downloaded / total) * 100, 1)
                    last_progress["value"] = pct

        def match_filter_strict(info_dict):
            """
            Фильтрует видео по трём критериям:
            1. Название: отклоняет slowed/reverb/remix и т.д.
            2. Схожесть > 60% или содержит название/артиста.
            3. Длительность: допуск ±8 секунд от Spotify-трека.
            """
            yt_title_raw = info_dict.get("title") or "Unknown"
            yt_title = yt_title_raw.lower()
            yt_duration = info_dict.get("duration")
            spotify_title_lower = title.lower()

            for word in bad_words:
                if word in yt_title and word not in spotify_title_lower:
                    msg = f"Отклонено: найдено слово '{word}'"
                    print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}'")
                    return msg

            # Используем оригинальный artist (с запятыми) для корректного разделения
            all_artists = [a.strip().lower() for a in artist.split(',')]
            primary_artist_lower = all_artists[0]
            clean_t_lower = clean_title.lower()

            # Проверяем наличие ЛЮБОГО артиста в заголовке видео
            has_any_artist = any(a in yt_title for a in all_artists)
            has_title = clean_t_lower in yt_title

            # Считаем схожесть по нескольким вариантам
            similarities = []
            # Полное сравнение: "артист название"
            similarities.append(difflib.SequenceMatcher(None, yt_title, f"{primary_artist_lower} {clean_t_lower}").ratio())
            # Только название (важно для коротких треков типа "CRUNK")
            similarities.append(difflib.SequenceMatcher(None, yt_title, clean_t_lower).ratio())
            # Сравнение с форматом "артист - название"
            similarities.append(difflib.SequenceMatcher(None, yt_title, f"{primary_artist_lower} - {clean_t_lower}").ratio())
            # Для каждого артиста отдельно
            for a in all_artists:
                similarities.append(difflib.SequenceMatcher(None, yt_title, f"{a} {clean_t_lower}").ratio())
            max_sim = max(similarities)

            # Принимаем если: (любой артист + название в заголовке) ИЛИ (только название + схожесть >= 0.4) ИЛИ (схожесть >= 0.6)
            title_match = has_title and max_sim >= 0.4
            artist_title_match = has_any_artist and has_title
            similarity_match = max_sim >= 0.6

            if not (artist_title_match or title_match or similarity_match):
                msg = f"Отклонено: низкая схожесть ({max_sim:.2f})"
                print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}'")
                return msg

            if target_duration > 0 and yt_duration:
                diff = abs(yt_duration - target_duration)
                if diff > 8:
                    msg = f"Отклонено: разница во времени {diff:.0f}с"
                    print(f"[Фильтр] ❌ {msg} | Видео: '{yt_title_raw}' ({yt_duration:.0f}с), Оригинал ({target_duration:.0f}с)")
                    return msg

            dur_str = f"{yt_duration:.0f}с" if yt_duration else "?с"
            print(f"[Фильтр] ✅ Принято: '{yt_title_raw}' ({dur_str}) [sim={max_sim:.2f}]")
            return None

        def get_ydl_opts(use_strict, custom_outtmpl=None):
            import os
            from pathlib import Path
            current_dir = str(Path(__file__).resolve().parent)
            if current_dir not in os.environ["PATH"]:
                os.environ["PATH"] = current_dir + os.pathsep + os.environ["PATH"]

            opts = {
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }],
                "outtmpl": custom_outtmpl or str(config.DOWNLOADS_DIR / f"{safe_name}.%(ext)s"),
                "quiet": True,
                "no_warnings": True,
                "progress_hooks": [progress_hook],
                "noplaylist": True,
            }
            if use_strict:
                opts["match_filter"] = match_filter_strict
            if config.COOKIES_FILE.exists():
                opts["cookiefile"] = str(config.COOKIES_FILE)
            return opts

        if config.COOKIES_FILE.exists():
            print(f"🍪 Используем куки из {config.COOKIES_FILE}")
        else:
            print("⚠️  Файл cookies.txt не найден, пробуем скачать анонимно")

        loop = asyncio.get_event_loop()

        def do_strict_search(plan):
            """Выполнение строгого поиска по заданному плану."""
            last_err = None
            for query, use_strict in plan:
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
                            raise RuntimeError("Скачанный файл пустой или повреждён (< 50KB)")
                        print(f"✅ Скачан: {output_path.name}")
                        return None
                    else:
                        raise FileNotFoundError(f"Файл {output_path.name} не был создан FFmpeg.")
                except Exception as e:
                    print(f"⚠️  Запрос '{query}' не сработал: {e}")
                    last_err = e
                    if output_path.exists():
                        output_path.unlink(missing_ok=True)
                    continue
            return last_err

        def do_parachutes():
            """Этап 3: Слепые парашюты SC → YT (последняя инстанция yt-dlp)."""
            last_err = None
            if "sc" in services:
                fallback_query_sc = f"scsearch1:{clean_title}"
                try:
                    print(f"🪂 Парашют SC (без фильтра): {fallback_query_sc}")
                    opts_fallback = get_ydl_opts(use_strict=False, custom_outtmpl=str(output_path.with_suffix(".%(ext)s")))
                    with yt_dlp.YoutubeDL(opts_fallback) as ydl:
                        info = ydl.extract_info(fallback_query_sc, download=True)
                        if not info:
                            raise RuntimeError("Парашют SC: yt-dlp вернул пустой результат")
                    if output_path.exists():
                        if output_path.stat().st_size < 50000:
                            output_path.unlink(missing_ok=True)
                            raise RuntimeError("Парашют SC: файл пустой или повреждён (< 50KB)")
                        print(f"✅ Скачан (парашют SC): {output_path.name}")
                        return None
                    else:
                        raise FileNotFoundError(f"Парашют SC: файл {output_path.name} не создан.")
                except Exception as e_fb:
                    print(f"❌ Парашют SC тоже не сработал: {e_fb}")
                    last_err = e_fb

            if "yt" in services:
                fallback_query = f"ytsearch1:{clean_artist} {clean_title}"
                try:
                    print(f"🪂 Парашют YT (без фильтра): {fallback_query}")
                    opts_fallback = get_ydl_opts(use_strict=False, custom_outtmpl=str(output_path.with_suffix(".%(ext)s")))
                    with yt_dlp.YoutubeDL(opts_fallback) as ydl:
                        info = ydl.extract_info(fallback_query, download=True)
                        if not info:
                            raise RuntimeError("Парашют YT: yt-dlp вернул пустой результат")
                    if output_path.exists():
                        if output_path.stat().st_size < 50000:
                            output_path.unlink(missing_ok=True)
                            raise RuntimeError("Парашют YT: файл пустой или повреждён (< 50KB)")
                        print(f"✅ Скачан (парашют YT): {output_path.name}")
                        return None
                    else:
                        raise FileNotFoundError(f"Парашют YT: файл {output_path.name} не создан.")
                except Exception as e_fb:
                    print(f"❌ Парашют YT тоже не сработал: {e_fb}")
                    last_err = e_fb

            return last_err

        await send_status("downloading", 0)

        # ─── Этап 1: mp3party (Высший приоритет) ────────────────────────────
        if not output_path.exists() and "mp3party" in services:
            print("🌐 Пытаемся сначала найти оригинал на mp3party.net...")
            await send_status("searching", 0)
            mp3party_ok = await fallback_download_mp3party(
                artist=artist,
                title=title,
                output_path=output_path,
                target_duration=target_duration,
                bad_words=bad_words,
            )
            if mp3party_ok:
                print("✅ MP3Party нашёл трек, пропускаем YouTube, SoundCloud и парашюты.")

        # ─── Этап 2: Строгий поиск YouTube ──────────────────────────────────
        if not output_path.exists() and search_plan_yt:
            strict_task_yt = loop.run_in_executor(None, do_strict_search, search_plan_yt)
            while not strict_task_yt.done():
                await asyncio.sleep(0.5)
                await send_status("downloading", last_progress["value"])
            ydl_result = await strict_task_yt
                
        # ─── Этап 3: Строгий поиск SoundCloud ───────────────────────────────
        if not output_path.exists() and search_plan_sc:
            print("🌐 Возвращаемся к поиску SoundCloud...")
            strict_task_sc = loop.run_in_executor(None, do_strict_search, search_plan_sc)
            while not strict_task_sc.done():
                await asyncio.sleep(0.5)
                await send_status("downloading", last_progress["value"])
            ydl_result = await strict_task_sc

        # ─── Этап 4: Слепые парашюты (если предыдущие этапы не помогли) ─────
        if not output_path.exists():
            if use_parachute:
                parachute_dir = config.DOWNLOADS_DIR / "парашут"
                parachute_dir.mkdir(exist_ok=True, parents=True)
                output_path = parachute_dir / f"{safe_name}.mp3"
                is_parachute_used = True

                parachute_task = loop.run_in_executor(None, do_parachutes)
                while not parachute_task.done():
                    await asyncio.sleep(0.5)
                    await send_status("downloading", last_progress["value"])
                ydl_result = await parachute_task
            else:
                ydl_result = "Трек не найден (парашюты отключены)"

        # ─── Этап 4: Финал ──────────────────────────────────────────────────
        if not output_path.exists():
            raise RuntimeError(
                f"Не удалось скачать трек '{title} - {artist}' ни по одному запросу. "
                f"Последняя ошибка yt-dlp: {ydl_result}"
            )

        # 2. Тегирование — запись метаданных ID3
        await send_status("tagging", 100, is_parachute=is_parachute_used)

        try:
            audio = MP3(str(output_path), ID3=ID3)
        except ID3NoHeaderError:
            audio = MP3(str(output_path))
            audio.add_tags()

        if audio.tags is None:
            audio.add_tags()

        audio.tags.add(TIT2(encoding=3, text=title))
        audio.tags.add(TPE1(encoding=3, text=artist))
        audio.tags.add(TALB(encoding=3, text=album))

        # 3. Вшиваем обложку из Spotify или Deezer
        if not cover_url:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                # 1. Пробуем Spotify OEmbed
                if track_id and ("spotify:track:" in track_id or (len(track_id) == 22 and track_id.isalnum())):
                    url_id = track_id if "spotify:track:" in track_id else f"spotify:track:{track_id}"
                    try:
                        print(f"🔄 Пробуем получить обложку через OEmbed как запасной вариант для {title}...")
                        async with session.get(f"https://open.spotify.com/oembed?url={url_id}", timeout=10) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                cover_url = data.get("thumbnail_url", "")
                    except Exception as e:
                        print(f"⚠️ Ошибка fallback OEmbed: {e}")
                
                # 2. Если всё ещё нет обложки, ищем в Deezer API
                if not cover_url:
                    try:
                        print(f"🔄 Пробуем получить обложку через Deezer API для {title}...")
                        import urllib.parse
                        query = f"{artist} {title}".strip()
                        encoded_query = urllib.parse.quote(query)
                        deezer_url = f"https://api.deezer.com/search?q={encoded_query}&limit=1"
                        
                        async with session.get(deezer_url, timeout=10) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                if data.get("data") and len(data["data"]) > 0:
                                    album_data = data["data"][0].get("album", {})
                                    cover_url = album_data.get("cover_xl") or album_data.get("cover_big") or album_data.get("cover", "")
                    except Exception as e:
                        print(f"⚠️ Ошибка fallback Deezer: {e}")

        if cover_url:
            cover_data = _download_cover(cover_url)
            if cover_data:
                mime = "image/png" if cover_data[:4] == b'\x89PNG' else "image/jpeg"
                audio.tags.add(APIC(
                    encoding=3, mime=mime, type=3, desc="Cover", data=cover_data,
                ))
                print(f"✅ Обложка вшита в '{title}'")
            else:
                print(f"⚠️ Обложка не вшита для '{title}' (не удалось скачать)")
        else:
            print(f"⚠️ cover_url пустой, обложка не будет вшита для '{title}'")

        audio.save(v2_version=3)
        await send_status("done", 100, is_parachute=is_parachute_used)

    except Exception as e:
        error_msg = str(e)
        print(f"❌ Ошибка при скачивании '{title} - {artist}': {error_msg}")
        traceback.print_exc()
        await send_status("error", 0, error=error_msg)


async def download_by_url(track: Dict[str, Any], url: str, websocket: WebSocket):
    """
    Скачивает трек по указанной пользователем ссылке (YouTube, SoundCloud, прямой URL).
    Сохраняет в основную папку, прописывает ID3-теги, удаляет старый парашют-файл.
    """
    track_id = track["id"]
    title = track["title"]
    artist = track["artist"]
    album = track["album"]
    cover_url = track.get("cover_url", "")

    safe_name = sanitize_filename(f"{artist} - {title}")
    output_path = config.DOWNLOADS_DIR / f"{safe_name}.mp3"
    parachute_path = config.DOWNLOADS_DIR / "парашут" / f"{safe_name}.mp3"

    async def send_status(status: str, progress: float = 0, error: str = ""):
        try:
            await websocket.send_json({
                "track_id": track_id,
                "status": status,
                "progress": progress,
                "error": error,
                "filename": f"{safe_name}.mp3",
            })
        except Exception:
            pass

    try:
        await send_status("downloading", 0)

        import os
        current_dir = str(Path(__file__).resolve().parent)
        if current_dir not in os.environ["PATH"]:
            os.environ["PATH"] = current_dir + os.pathsep + os.environ["PATH"]

        # Проверяем, является ли URL ссылкой на mp3party.net
        is_mp3party_url = "mp3party.net" in url.lower()

        is_direct_url = not any(domain in url.lower() for domain in [
            "youtube.com", "youtu.be", "soundcloud.com", "music.youtube.com",
            "mp3party.net",
        ])

        loop = asyncio.get_event_loop()

        if is_mp3party_url:
            # Ссылка на mp3party.net — извлекаем ID трека и скачиваем с CDN
            import aiohttp
            mp3party_match = re.search(r'/music/(\d+)', url)
            if not mp3party_match:
                raise RuntimeError(f"Не удалось извлечь ID трека из mp3party URL: {url}")
            track_id_mp3 = mp3party_match.group(1)
            print(f"🌐 [mp3party] Скачивание по прямой ссылке, ID: {track_id_mp3}")

            await send_status("downloading", 10)
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/125.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            }

            async with aiohttp.ClientSession() as session:
                # Сначала «посещаем» страницу трека (для корректных cookie/referer)
                track_page_url = f"https://mp3party.net/music/{track_id_mp3}"
                try:
                    async with session.get(track_page_url, headers=headers, timeout=15) as _:
                        pass
                except Exception:
                    pass

                dl_headers = {**headers, "Referer": "https://mp3party.net/"}
                urls_to_try = [
                    f"https://dl2.mp3party.net/online/{track_id_mp3}.mp3",
                    f"https://dl2.mp3party.net/download/{track_id_mp3}",
                ]

                # Пробуем получить CDN URL через API
                api_url = "https://mp3party.net/song_permissions/"
                api_headers = {**headers, "Referer": track_page_url, "X-Requested-With": "XMLHttpRequest"}
                try:
                    async with session.post(api_url, headers=api_headers, json={"ids": [track_id_mp3]}, timeout=15) as api_resp:
                        if api_resp.status == 200:
                            api_data = await api_resp.json()
                            if isinstance(api_data, dict):
                                cdn_play = api_data.get("cdn_play_url")
                                cdn_dl = api_data.get("cdn_download_url")
                                if cdn_play:
                                    urls_to_try.insert(0, cdn_play)
                                if cdn_dl:
                                    urls_to_try.append(cdn_dl)
                except Exception as e:
                    print(f"[mp3party] ⚠️ Ошибка API song_permissions: {e}")

                urls_to_try = list(dict.fromkeys(urls_to_try))
                data = None
                for dl_url in urls_to_try:
                    try:
                        print(f"[mp3party] ⬇️  Пробую (в несколько потоков): {dl_url}")
                        chunk = await fast_download(session, dl_url, dl_headers, num_chunks=8)
                        if chunk and len(chunk) > 50000:
                            data = chunk
                            print(f"[mp3party] ✅ Получен файл: {len(chunk) // 1024} KB")
                            break
                        elif chunk:
                            print(f"[mp3party] ⚠️ Слишком маленький ({len(chunk)} байт), пробую следующий URL")
                        else:
                            print(f"[mp3party] ⚠️ Файл не получен")
                    except Exception as dl_err:
                        print(f"[mp3party] ⚠️ Ошибка загрузки: {dl_err}")

                if not data or len(data) < 50000:
                    raise RuntimeError(f"Не удалось скачать файл с mp3party (ID: {track_id_mp3})")

                with open(output_path, "wb") as f:
                    f.write(data)
                print(f"[mp3party] ✅ Скачан по ссылке: {output_path.name} ({len(data) // 1024} KB)")
            await send_status("downloading", 90)

        elif is_direct_url and (url.lower().endswith(".mp3") or "mp3" in url.lower()):
            # Прямая ссылка на mp3 — скачиваем через aiohttp
            import aiohttp
            await send_status("downloading", 10)
            async with aiohttp.ClientSession() as session:
                headers = {
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/125.0.0.0 Safari/537.36"
                    ),
                }
                async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=120), allow_redirects=True) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status} при скачивании файла")
                    data = await resp.read()
                    if len(data) < 50000:
                        raise RuntimeError(f"Файл слишком маленький ({len(data)} байт)")
                    with open(output_path, "wb") as f:
                        f.write(data)
            await send_status("downloading", 90)
        else:
            # YouTube / SoundCloud / другой сайт — yt-dlp
            last_progress = {"value": 0}

            def progress_hook(d):
                if d["status"] == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    downloaded = d.get("downloaded_bytes", 0)
                    if total > 0:
                        last_progress["value"] = round((downloaded / total) * 100, 1)

            opts = {
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }],
                "outtmpl": str(output_path.with_suffix(".%(ext)s")),
                "quiet": True,
                "no_warnings": True,
                "progress_hooks": [progress_hook],
                "noplaylist": True,
            }
            if config.COOKIES_FILE.exists():
                opts["cookiefile"] = str(config.COOKIES_FILE)

            def do_download():
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if not info:
                        raise RuntimeError("yt-dlp вернул пустой результат")
                return info

            task = loop.run_in_executor(None, do_download)
            while not task.done():
                await asyncio.sleep(0.5)
                await send_status("downloading", last_progress["value"])
            await task

        if not output_path.exists():
            raise RuntimeError(f"Файл {output_path.name} не был создан")
        if output_path.stat().st_size < 50000:
            output_path.unlink(missing_ok=True)
            raise RuntimeError("Скачанный файл пустой или повреждён (<50KB)")

        # Тегирование ID3
        await send_status("tagging", 100)
        try:
            audio = MP3(str(output_path), ID3=ID3)
        except HeaderNotFoundError:
            # Файл не является валидным MP3 — возможно, скачалась HTML-страница
            output_path.unlink(missing_ok=True)
            raise RuntimeError(
                "Скачанный файл не является MP3 (can't sync to MPEG frame). "
                "Возможно, сервер вернул HTML вместо аудиофайла."
            )
        except ID3NoHeaderError:
            audio = MP3(str(output_path))
            audio.add_tags()

        if audio.tags is None:
            audio.add_tags()

        audio.tags.add(TIT2(encoding=3, text=title))
        audio.tags.add(TPE1(encoding=3, text=artist))
        audio.tags.add(TALB(encoding=3, text=album))

        if not cover_url:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                if track_id and ("spotify:track:" in track_id or (len(track_id) == 22 and track_id.isalnum())):
                    url_id = track_id if "spotify:track:" in track_id else f"spotify:track:{track_id}"
                    try:
                        print(f"🔄 Пробуем получить обложку через OEmbed как запасной вариант для {title}...")
                        async with session.get(f"https://open.spotify.com/oembed?url={url_id}", timeout=10) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                cover_url = data.get("thumbnail_url", "")
                    except Exception as e:
                        print(f"⚠️ Ошибка fallback OEmbed: {e}")

                if not cover_url:
                    try:
                        print(f"🔄 Пробуем получить обложку через Deezer API для {title}...")
                        import urllib.parse
                        query = f"{artist} {title}".strip()
                        encoded_query = urllib.parse.quote(query)
                        deezer_url = f"https://api.deezer.com/search?q={encoded_query}&limit=1"
                        
                        async with session.get(deezer_url, timeout=10) as resp:
                            if resp.status == 200:
                                data = await resp.json()
                                if data.get("data") and len(data["data"]) > 0:
                                    album_data = data["data"][0].get("album", {})
                                    cover_url = album_data.get("cover_xl") or album_data.get("cover_big") or album_data.get("cover", "")
                    except Exception as e:
                        print(f"⚠️ Ошибка fallback Deezer: {e}")

        if cover_url:
            cover_data = _download_cover(cover_url)
            if cover_data:
                mime = "image/png" if cover_data[:4] == b'\x89PNG' else "image/jpeg"
                audio.tags.add(APIC(
                    encoding=3, mime=mime, type=3, desc="Cover", data=cover_data,
                ))
                print(f"✅ Обложка вшита в '{title}'")
            else:
                print(f"⚠️ Обложка не вшита для '{title}' (не удалось скачать)")
        else:
            print(f"⚠️ cover_url пустой, обложка не будет вшита для '{title}'")

        audio.save(v2_version=3)

        # Удаляем старый парашют-файл
        if parachute_path.exists():
            parachute_path.unlink(missing_ok=True)
            print(f"🗑️ Удалён парашют-файл: {parachute_path.name}")

        await send_status("done", 100)
        print(f"✅ Скачан по ссылке: {output_path.name}")

    except Exception as e:
        error_msg = str(e)
        print(f"❌ Ошибка при скачивании по ссылке '{title} - {artist}': {error_msg}")
        traceback.print_exc()
        await send_status("error", 0, error=error_msg)
