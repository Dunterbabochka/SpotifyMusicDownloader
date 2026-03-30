"""
mp3party.py — Резервный источник: поиск и скачивание треков с mp3party.net.
"""

import re
import difflib
import asyncio

import aiohttp
from bs4 import BeautifulSoup

from utils import parse_duration_str


async def download_chunk(session, url, headers, begin, end):
    chunk_headers = headers.copy()
    chunk_headers['Range'] = f"bytes={begin}-{end}"
    async with session.get(url, headers=chunk_headers, timeout=aiohttp.ClientTimeout(total=60), allow_redirects=True) as resp:
        if resp.status in (200, 206):
            return await resp.read()
        else:
            raise Exception(f"HTTP {resp.status} for range {begin}-{end}")

async def fast_download(session, url, headers, num_chunks=8):
    try:
        # Проверяем поддержку Range запросов для многопоточного скачивания
        test_headers = headers.copy()
        test_headers['Range'] = "bytes=0-1"
        async with session.get(url, headers=test_headers, allow_redirects=True, timeout=10) as resp:
            content_range = resp.headers.get('Content-Range')
            if resp.status == 206 and content_range:
                match = re.search(r'/(\d+)$', content_range)
                if match:
                    size = int(match.group(1))
                    if size > 50000:
                        chunk_size = size // num_chunks
                        tasks = []
                        for i in range(num_chunks):
                            begin = i * chunk_size
                            end = begin + chunk_size - 1 if i < num_chunks - 1 else size - 1
                            tasks.append(download_chunk(session, url, headers, begin, end))
                        
                        parts = await asyncio.gather(*tasks, return_exceptions=True)
                        if all(not isinstance(p, Exception) for p in parts):
                            return b"".join(parts)
                        else:
                            for p in parts:
                                if isinstance(p, Exception):
                                    print(f"[mp3party] ⚠️ Ошибка чанка: {p}")
    except Exception as e:
        print(f"[mp3party] ⚠️ Параллельное скачивание недоступно ({e})")

    # Fallback: обычная загрузка
    async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=60), allow_redirects=True) as resp:
        if resp.status == 200:
            return await resp.read()
    return None


async def fallback_download_mp3party(
    artist: str,
    title: str,
    output_path,
    target_duration: float,
    bad_words: list,
) -> bool:
    """
    Шаг 6 (последняя инстанция): Ищет и скачивает трек с mp3party.net.
    Парсит HTML поиска, фильтрует по названию и длительности,
    скачивает mp3 напрямую.
    Возвращает True если файл успешно сохранён, иначе False.
    """
    # Используем только первого исполнителя для поиска, чтобы повысить релевантность
    primary_artist = artist.split(',')[0].split('&')[0].strip()
    
    import unicodedata
    # Очищаем название от диакритики (например, COMË N GO -> COME N GO)
    normalized_title = ''.join(c for c in unicodedata.normalize('NFD', title) if unicodedata.category(c) != 'Mn')
    
    # mp3party лучше ищет, когда запрос в формате "Исполнитель - Название" (в нижнем регистре)
    query = f"{primary_artist} - {normalized_title}".lower()
    
    import urllib.parse
    search_url = f"https://mp3party.net/search?q={urllib.parse.quote_plus(query)}"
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
                track_links = soup.select("a[href^='/music/']")

            if not track_links:
                print("[mp3party] ❌ Треки не найдены на странице")
                return False

            print(f"[mp3party] Найдено {len(track_links)} результатов")

            # ── 3. Перебираем кандидатов ──
            for link in track_links[:5]:
                link_text = link.get_text(strip=True)
                link_href = link.get("href", "")

                match = re.search(r"/music/(\d+)", link_href)
                if not match:
                    continue
                track_id = match.group(1)

                # Фильтр: слова-паразиты
                link_text_lower = link_text.lower()
                bad_found = False
                for word in bad_words:
                    if word in link_text_lower and word not in spotify_title_lower:
                        print(f"[mp3party] ❌ Отклонено ('{word}'): {link_text}")
                        bad_found = True
                        break
                if bad_found:
                    continue

                # Фильтр: схожесть названия (>50% или содержит основные слова)
                expected = f"{artist} {normalized_title}".lower()
                sim = difflib.SequenceMatcher(None, link_text_lower, expected).ratio()
                
                primary_artist_lower = primary_artist.lower()
                clean_title = re.sub(r'\(.*?\)|\[.*?\]', '', normalized_title).strip().lower()
                
                is_substring_match = (primary_artist_lower in link_text_lower) and (clean_title in link_text_lower)
                
                if (not is_substring_match) and (sim < 0.5):
                    print(f"[mp3party] ❌ Низкая схожесть ({sim:.2f}): {link_text}")
                    continue

                # Фильтр: длительность
                parent = link.find_parent()
                dur_text = ""
                if parent:
                    dur_span = parent.find("span", class_="track__duration")
                    if dur_span:
                        dur_text = dur_span.get_text(strip=True)
                    else:
                        dur_match = re.search(r"(\d{1,2}:\d{2})", parent.get_text())
                        if dur_match:
                            dur_text = dur_match.group(1)

                if dur_text and target_duration > 0:
                    track_dur = parse_duration_str(dur_text)
                    if track_dur > 0 and abs(track_dur - target_duration) > 10:
                        print(f"[mp3party] ❌ Длительность не совпадает: {dur_text} ({track_dur}с) vs {target_duration:.0f}с | {link_text}")
                        continue

                print(f"[mp3party] ✅ Кандидат прошёл фильтры: {link_text} (ID: {track_id})")

                # ── 4. Скачиваем mp3 ──
                track_url = f"https://mp3party.net/music/{track_id}"
                try:
                    async with session.get(track_url, headers=headers, timeout=15) as _:
                        pass
                except Exception as e:
                    print(f"[mp3party] ⚠️ Ошибка при загрузке страницы трека: {e}")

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
                                if cdn_play: urls_to_try.insert(0, cdn_play)
                                if cdn_dl: urls_to_try.append(cdn_dl)
                except Exception as e:
                    print(f"[mp3party] ⚠️ Ошибка API song_permissions: {e}")

                urls_to_try = list(dict.fromkeys(urls_to_try))
                dl_headers = {**headers, "Referer": "https://mp3party.net/"}

                data = None
                for url in urls_to_try:
                    try:
                        print(f"[mp3party] ⬇️  Пробую (в несколько потоков): {url}")
                        chunk = await fast_download(session, url, dl_headers, num_chunks=8)
                        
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
                    print(f"[mp3party] ❌ Не удалось скачать файл (data={len(data) if data else 0} байт)")
                    continue

                with open(output_path, "wb") as f:
                    f.write(data)

                print(f"[mp3party] ✅ Скачан: {output_path.name} ({len(data) // 1024} KB)")
                return True

            print("[mp3party] ❌ Ни один кандидат не прошёл фильтры")
            return False

    except Exception as e:
        print(f"[mp3party] ❌ Ошибка: {e}")
        return False
