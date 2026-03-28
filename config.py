"""
config.py — Глобальные настройки и инициализация приложения.
"""

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# ─── Папка для скачанных файлов ──────────────────────────────────────────────
default_path = os.path.join(os.path.expanduser("~"), "Desktop", "SpotifyDownloads")
DOWNLOADS_DIR = Path(default_path)
DOWNLOADS_DIR.mkdir(exist_ok=True, parents=True)

# Путь к файлу с куками YouTube (Netscape-формат)
COOKIES_FILE = Path("cookies.txt")

# ─── Инициализация FastAPI ───────────────────────────────────────────────────
app = FastAPI(title="Spotify Music Downloader", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
