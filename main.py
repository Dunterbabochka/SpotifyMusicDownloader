"""
Spotify Music Downloader — точка входа.
Импортирует все модули и запускает сервер.

Структура проекта:
  config.py        — настройки, инициализация FastAPI
  spotify_utils.py — получение данных плейлиста/трека с Spotify
  utils.py         — вспомогательные функции (санитизация, парсинг)
  mp3party.py      — резервный источник mp3party.net
  downloader.py    — скачивание трека, теги ID3, обложка
  api.py           — REST-эндпоинты и WebSocket
"""

from config import app                  # noqa: F401  — FastAPI-экземпляр
import api                              # noqa: F401  — регистрирует роуты
from fastapi.staticfiles import StaticFiles

# ВАЖНО: монтируем после всех API-роутов, чтобы "/" не перехватывал API-запросы
app.mount("/", StaticFiles(directory="static", html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    print("🎵 Spotify Music Downloader запущен!")
    print("   Откройте http://localhost:8000 в браузере.")
    uvicorn.run(app, host="0.0.0.0", port=8000) 
