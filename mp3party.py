"""
mp3party.py — Резервный источник: поиск и скачивание треков с mp3party.net.
"""

import asyncio
import difflib
import logging
import re
import unicodedata
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from matching import contains_match_term
from utils import parse_duration_str

logger = logging.getLogger(__name__)
MAX_MP3_BYTES = 128 * 1024 * 1024


@dataclass
class MP3PartyDownloadResult:
    """Structured MP3Party result suitable for a shareable diagnostic report."""

    downloaded: bool = False
    selected: dict[str, Any] | None = None
    queries: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration_tolerance: float = 10.0

    def diagnostic(self) -> dict[str, Any]:
        return {
            "source": "mp3party",
            "status": "selected" if self.downloaded else "no_match",
            "queries": self.queries,
            "candidates": self.candidates,
            "errors": self.errors,
            "duration_tolerance": self.duration_tolerance,
        }


def _clean_title_for_search(title: str) -> str:
    """
    Убирает из названия трека скобки/квадратные скобки с содержимым,
    типичные для Spotify: '(with The Weeknd)', '(feat. Lil Uzi Vert)',
    '[Deluxe Edition]', и т.д.
    Также убирает диакритику (COMË → COME).
    """
    # Убираем диакритику
    cleaned = "".join(
        c for c in unicodedata.normalize("NFD", title) if unicodedata.category(c) != "Mn"
    )
    # Убираем содержимое скобок и квадратных скобок
    cleaned = re.sub(r"\s*\(.*?\)", "", cleaned)
    cleaned = re.sub(r"\s*\[.*?\]", "", cleaned)
    # Убираем лишние пробелы
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


async def _read_limited(response, limit: int) -> bytes:
    if response.content_length is not None and response.content_length > limit:
        raise ValueError("MP3 превышает допустимый размер.")
    data = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(data) + len(chunk) > limit:
            raise ValueError("MP3 превышает допустимый размер.")
        data.extend(chunk)
    return bytes(data)


async def download_chunk(session, url, headers, begin, end, size):
    chunk_headers = {**headers, "Range": f"bytes={begin}-{end}"}
    async with session.get(
        url, headers=chunk_headers, timeout=aiohttp.ClientTimeout(total=60), allow_redirects=True
    ) as resp:
        expected = f"bytes {begin}-{end}/{size}"
        if resp.status != 206 or resp.headers.get("Content-Range") != expected:
            raise ValueError(f"Сервер не подтвердил диапазон {begin}-{end}.")
        data = await _read_limited(resp, end - begin + 1)
        if len(data) != end - begin + 1:
            raise ValueError("Неполный фрагмент MP3.")
        return data


async def fast_download(session, url, headers, num_chunks=8):
    headers = {**headers, "Accept-Encoding": "identity"}
    size = 0
    try:
        # Release the probe connection before scheduling parts on the same host.
        async with session.get(
            url, headers={**headers, "Range": "bytes=0-1"}, allow_redirects=True, timeout=10
        ) as resp:
            if resp.status == 200:
                return await _read_limited(resp, MAX_MP3_BYTES)
            if resp.status == 206:
                match = re.fullmatch(r"bytes 0-1/(\d+)", resp.headers.get("Content-Range", ""))
                if match:
                    size = int(match.group(1))
        if size > MAX_MP3_BYTES:
            return None
        if size > 50_000 and 1 < num_chunks <= 16:
            tasks = [
                download_chunk(
                    session,
                    url,
                    headers,
                    i * size // num_chunks,
                    (i + 1) * size // num_chunks - 1,
                    size,
                )
                for i in range(num_chunks)
            ]
            parts = await asyncio.gather(*tasks, return_exceptions=True)
            if all(isinstance(part, bytes) for part in parts):
                return b"".join(parts)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        logger.debug("Range download failed", exc_info=True)

    async with session.get(
        url, headers=headers, timeout=aiohttp.ClientTimeout(total=60), allow_redirects=True
    ) as resp:
        if resp.status == 200:
            data = await _read_limited(resp, size or MAX_MP3_BYTES)
            if not size or len(data) == size:
                return data
    return None


async def fallback_download_mp3party(
    artist: str,
    title: str,
    output_path,
    target_duration: float,
    bad_words: list,
    duration_tolerance: float = 10.0,
    accept_metadata: Callable[[dict], bool] | None = None,
    accept_audio: Callable[[dict], Awaitable[bool]] | None = None,
) -> MP3PartyDownloadResult:
    """
    Ищет и скачивает трек с mp3party.net.
    Парсит HTML поиска, фильтрует по названию и длительности,
    скачивает mp3 напрямую.
    Возвращает структурированный результат с выбранными и отклонёнными кандидатами.
    """
    # Используем только первого исполнителя для поиска, чтобы повысить релевантность
    result = MP3PartyDownloadResult()
    result.duration_tolerance = duration_tolerance
    primary_artist = artist.split(",")[0].split("&")[0].strip()

    # Очищаем название: убираем скобки (with ..., feat. ...) и диакритику
    clean_title = _clean_title_for_search(title)
    # Оригинальное название (без диакритики) для фильтрации результатов
    normalized_title = "".join(
        c for c in unicodedata.normalize("NFD", title) if unicodedata.category(c) != "Mn"
    )

    # Формируем список поисковых запросов:
    # 1) Очищенное название (без скобок) — основной запрос
    # 2) Полное название (со скобками) — запасной, если первый ничего не даёт
    search_queries = []
    q_clean = f"{primary_artist} - {clean_title}".lower()
    q_full = f"{primary_artist} - {normalized_title}".lower()
    search_queries.append(q_clean)
    if q_full != q_clean:
        search_queries.append(q_full)
    # Some long titles are truncated in the catalogue. Only shorten the search
    # query, never the Spotify title used to score and verify the resulting file.
    words = clean_title.split()
    if len(words) >= 5:
        search_queries.append(f"{primary_artist} - {' '.join(words[:3])}".lower())

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/125.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    clean_title_lower = clean_title.lower()
    required_modifiers = [word for word in bad_words if contains_match_term(title, word)]

    try:
        async with aiohttp.ClientSession() as session:
            # ── Перебираем поисковые запросы (очищенный → полный) ──
            track_links = []
            used_query = search_queries[0]
            for q_idx, query in enumerate(search_queries):
                cur_url = f"https://mp3party.net/search?q={urllib.parse.quote_plus(query)}"
                query_report: dict[str, Any] = {
                    "query": query,
                    "url": cur_url,
                    "status": "requested",
                    "results": 0,
                }
                result.queries.append(query_report)
                logger.info(f"🌐 [mp3party] Поиск ({q_idx + 1}/{len(search_queries)}): {cur_url}")
                async with session.get(
                    cur_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status != 200:
                        query_report["status"] = "http_error"
                        query_report["http_status"] = resp.status
                        logger.info(f"[mp3party] ❌ HTTP {resp.status}")
                        continue
                    html = await resp.text()

                soup = BeautifulSoup(html, "html.parser")
                track_links = soup.select("a.track__title")
                if not track_links:
                    track_links = soup.select("a[href^='/music/']")

                if track_links:
                    used_query = query
                    query_report["status"] = "results"
                    query_report["results"] = len(track_links)
                    break
                else:
                    query_report["status"] = "empty"
                    logger.info(f"[mp3party] ⚠️ Ничего не найдено по запросу: {query}")

            if not track_links:
                logger.info("[mp3party] ❌ Треки не найдены ни по одному запросу")
                return result

            logger.info(f"[mp3party] Найдено {len(track_links)} результатов (запрос: {used_query})")

            # ── 3. Перебираем кандидатов ──
            for link in track_links[:12]:
                link_text = link.get_text(strip=True)
                link_href = link.get("href", "")

                match = re.search(r"/music/(\d+)", link_href)
                if not match:
                    continue
                track_id = match.group(1)
                candidate_report: dict[str, Any] = {
                    "title": link_text,
                    "url": f"https://mp3party.net/music/{track_id}",
                    "duration": 0,
                    "similarity": 0,
                    "decision": "inspecting",
                    "reason": "",
                }
                result.candidates.append(candidate_report)

                # Фильтр: слова-паразиты
                link_text_lower = link_text.lower()
                candidate_modifiers = [
                    word for word in bad_words if contains_match_term(link_text, word)
                ]
                bad_found = False
                for word in candidate_modifiers:
                    if word not in required_modifiers:
                        candidate_report["decision"] = "rejected"
                        candidate_report["reason"] = f"запрещённый модификатор: {word}"
                        logger.info(f"[mp3party] ❌ Отклонено ('{word}'): {link_text}")
                        bad_found = True
                        break
                if bad_found:
                    continue
                missing_modifiers = [
                    word for word in required_modifiers if word not in candidate_modifiers
                ]
                if missing_modifiers:
                    candidate_report["decision"] = "rejected"
                    candidate_report["reason"] = (
                        "не совпадает версия трека: отсутствует " + ", ".join(missing_modifiers)
                    )
                    logger.info(
                        f"[mp3party] ❌ Не совпадает версия ({', '.join(missing_modifiers)}): {link_text}"
                    )
                    continue

                # Фильтр: схожесть названия (>50% или содержит основные слова)
                # Сравниваем и с полным названием, и с очищенным (без скобок)
                expected_full = f"{artist} {normalized_title}".lower()
                expected_clean = f"{artist} {clean_title}".lower()
                sim_full = difflib.SequenceMatcher(None, link_text_lower, expected_full).ratio()
                sim_clean = difflib.SequenceMatcher(None, link_text_lower, expected_clean).ratio()
                sim = max(sim_full, sim_clean)
                candidate_report["similarity"] = round(sim * 100, 1)

                primary_artist_lower = primary_artist.lower()

                # Проверяем совпадение по подстроке — и по полному, и по очищенному названию
                is_substring_match = (primary_artist_lower in link_text_lower) and (
                    clean_title_lower in link_text_lower
                    or re.sub(r"\(.*?\)|\[.*?\]", "", normalized_title).strip().lower()
                    in link_text_lower
                )

                if (not is_substring_match) and (sim < 0.5):
                    candidate_report["decision"] = "rejected"
                    candidate_report["reason"] = "сходство названия ниже 50%"
                    logger.info(f"[mp3party] ❌ Низкая схожесть ({sim:.2f}): {link_text}")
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
                    candidate_report["duration"] = track_dur
                    if track_dur > 0 and abs(track_dur - target_duration) > duration_tolerance:
                        candidate_report["decision"] = "rejected"
                        candidate_report["reason"] = (
                            f"разница длительности {abs(track_dur - target_duration):.1f} с больше допуска {duration_tolerance:.1f} с"
                        )
                        logger.info(
                            f"[mp3party] ❌ Длительность не совпадает: {dur_text} ({track_dur}с) vs {target_duration:.0f}с | {link_text}"
                        )
                        continue

                if accept_metadata is not None and not accept_metadata(candidate_report):
                    candidate_report["decision"] = "rejected"
                    continue
                logger.info(f"[mp3party] ✅ Кандидат прошёл фильтры: {link_text} (ID: {track_id})")

                # ── 4. Скачиваем mp3 ──
                candidate_report["decision"] = "download_attempt"
                candidate_report["reason"] = "прошёл фильтры названия и длительности"
                track_url = f"https://mp3party.net/music/{track_id}"
                try:
                    async with session.get(track_url, headers=headers, timeout=15) as _:
                        pass
                except Exception as e:
                    logger.info(f"[mp3party] ⚠️ Ошибка при загрузке страницы трека: {e}")

                api_url = "https://mp3party.net/song_permissions/"
                api_headers = {
                    **headers,
                    "Referer": track_url,
                    "X-Requested-With": "XMLHttpRequest",
                }

                urls_to_try = [
                    f"https://dl2.mp3party.net/online/{track_id}.mp3",
                    f"https://dl2.mp3party.net/download/{track_id}",
                ]

                try:
                    async with session.post(
                        api_url, headers=api_headers, json={"ids": [track_id]}, timeout=15
                    ) as api_resp:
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
                    logger.info(f"[mp3party] ⚠️ Ошибка API song_permissions: {e}")

                urls_to_try = list(dict.fromkeys(urls_to_try))
                dl_headers = {**headers, "Referer": "https://mp3party.net/"}

                data = None
                for url in urls_to_try:
                    try:
                        logger.debug("Trying MP3Party download for track %s", track_id)
                        chunk = await fast_download(session, url, dl_headers, num_chunks=8)

                        if chunk and len(chunk) > 50000:
                            data = chunk
                            logger.info(f"[mp3party] ✅ Получен файл: {len(chunk) // 1024} KB")
                            break
                        elif chunk:
                            logger.info(
                                f"[mp3party] ⚠️ Слишком маленький ({len(chunk)} байт), пробую следующий URL"
                            )
                        else:
                            logger.info("[mp3party] ⚠️ Файл не получен")
                    except Exception as dl_err:
                        logger.info(f"[mp3party] ⚠️ Ошибка загрузки: {dl_err}")

                if not data or len(data) < 50000:
                    candidate_report["decision"] = "download_failed"
                    candidate_report["reason"] = "не удалось получить MP3 размером не менее 50 КБ"
                    logger.info(
                        f"[mp3party] ❌ Не удалось скачать файл (data={len(data) if data else 0} байт)"
                    )
                    continue

                await asyncio.to_thread(output_path.write_bytes, data)
                if accept_audio is not None:
                    accepted = False
                    try:
                        accepted = await accept_audio(candidate_report)
                    finally:
                        if not accepted:
                            output_path.unlink(missing_ok=True)
                    if not accepted:
                        candidate_report["decision"] = "rejected"
                        continue

                logger.info(f"[mp3party] ✅ Скачан: {output_path.name} ({len(data) // 1024} KB)")
                candidate_report["decision"] = "selected"
                candidate_report["reason"] = (
                    "Файл прошёл проверку." if accept_audio else "Файл скачан."
                )
                candidate_report["file_size_bytes"] = len(data)
                result.downloaded = True
                result.selected = {
                    **candidate_report,
                    "query": used_query,
                }
                return result

            logger.info("[mp3party] ❌ Ни один кандидат не прошёл фильтры")
            return result

    except Exception as e:
        logger.info(f"[mp3party] ❌ Ошибка: {e}")
        result.errors.append(str(e))
        return result
