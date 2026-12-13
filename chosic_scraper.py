"""
chosic_scraper.py — Получение данных плейлиста через chosic.com.
"""

import hashlib
import logging
import time
from typing import Any

from bs4 import BeautifulSoup
from fastapi import HTTPException
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager


def _parse_duration(duration_str: str) -> int:
    """Конвертирует строку '3:45' в миллисекунды ms."""
    try:
        parts = duration_str.strip().split(":")
        if len(parts) == 2:
            m, s = int(parts[0]), int(parts[1])
            return (m * 60 + s) * 1000
        elif len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            return (h * 3600 + m * 60 + s) * 1000
        return 0
    except Exception:
        return 0


def fetch_playlist_tracks_chosic(playlist_url: str) -> tuple[str, str, str, list[dict[str, Any]]]:
    """
    Получает все треки из плейлиста Spotify через chosic.com.
    Возвращает (playlist_name, playlist_image, playlist_owner, tracks).
    Заметка: Chosic может не возвращать owner и image, поэтому мы вернем пустые/базовые значения.
    """
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    # Антибот
    chrome_options.add_argument(
        "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")

    logging.info(f"Запускаем Chrome для парсинга {playlist_url} через Chosic...")
    try:
        service = Service(ChromeDriverManager().install())
        driver = webdriver.Chrome(service=service, options=chrome_options)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Ошибка инициализации Selenium: {e}",
        ) from e

    playlist_name = "Chosic Playlist"
    playlist_image = ""
    playlist_owner = "Unknown"
    tracks = []

    try:
        driver.set_page_load_timeout(20)
        driver.get("https://www.chosic.com/spotify-playlist-exporter/")

        # Ждем загрузки инпута
        wait = WebDriverWait(driver, 15)
        input_elem = wait.until(EC.presence_of_element_located((By.ID, "search-word")))

        # Вводим URL
        input_elem.clear()
        input_elem.send_keys(playlist_url)

        # Нажимаем Start (#analyze)
        analyze_btn = driver.find_element(By.ID, "analyze")
        driver.execute_script("arguments[0].click();", analyze_btn)

        logging.info("Ожидание парсинга на сайте Chosic...")

        # Ждем появления таблицы с результатами (или кнопки выгрузки).
        # Сайт Chosic обычно генерирует .table-div и внутри <table>
        wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, ".table-div table tbody tr")))

        # Даем еще пару секунд на всякий случай для рендеринга всех строк
        time.sleep(3)

        # Парсим HTML таблицы
        html = driver.page_source
        soup = BeautifulSoup(html, "html.parser")

        # Пытаемся вытянуть название плейлиста
        # Chosic иногда выводит название в h2 или определенных тегах
        title_elem = soup.find("h2", id="pl-title") or soup.find("h2", class_="playlist-title")
        if title_elem:
            playlist_name = title_elem.text.strip()

        table = soup.select_one(".table-div table")
        if not table:
            raise Exception("Таблица с треками не найдена на странице Chosic.")

        # Парсим заголовки, чтобы знать индексы
        headers = []
        thead = table.find("thead")
        if thead:
            for th in thead.find_all("th"):
                headers.append(th.text.strip().lower())
        else:
            # Дефолт (если thead нет, что вряд ли)
            headers = [
                "#",
                "song",
                "artist",
                "bpm",
                "camelot",
                "energy",
                "added at",
                "duration",
                "popularity",
                "genres",
                "album",
            ]

        tbody = table.find("tbody") or table
        rows = tbody.find_all("tr")

        col_song = headers.index("song") if "song" in headers else 1
        col_artist = headers.index("artist") if "artist" in headers else 2
        col_duration = headers.index("duration") if "duration" in headers else 7
        col_album = headers.index("album") if "album" in headers else 10

        for i, row in enumerate(rows):
            # Пропускаем строку header-ов если попалась в tbody
            if row.find("th"):
                continue

            cells = row.find_all(["td", "th"])
            if len(cells) <= max(col_song, col_artist):
                continue

            title = (
                cells[col_song].text.replace("delete track", "").replace("Delete track", "").strip()
            )
            artist = cells[col_artist].text.strip()
            album = cells[col_album].text.strip() if col_album < len(cells) else ""
            duration_str = cells[col_duration].text.strip() if col_duration < len(cells) else "0:00"

            if not title or not artist:
                continue

            identity = "\n".join((artist, title, album, duration_str)).casefold()
            track_id = "chosic_" + hashlib.sha256(identity.encode()).hexdigest()[:24]
            duration_ms = _parse_duration(duration_str)

            tracks.append(
                {
                    "id": track_id,
                    "playlist_name": playlist_name,
                    "playlist_position": i + 1,
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "cover_url": "",  # Chosic table has no covers
                    "duration_ms": duration_ms,
                    "isrc": None,
                }
            )

        logging.info(f"Успешно спарсено {len(tracks)} треков через Chosic.")

    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"Не удалось получить данные с Chosic: {e}",
        ) from e
    finally:
        driver.quit()

    if not tracks:
        raise HTTPException(status_code=404, detail="Треки не найдены на Chosic.")

    return playlist_name, playlist_image, playlist_owner, tracks
