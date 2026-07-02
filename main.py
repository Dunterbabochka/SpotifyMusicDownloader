"""Spotify Music Downloader entry point."""

from fastapi.staticfiles import StaticFiles

import api  # noqa: F401  — registers API routes
from config import HOST, PORT, STATIC_DIR, app

# Mount after API routes so the root static route cannot shadow them.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    print("🎵 Spotify Music Downloader запущен!")
    print(f"   Откройте http://localhost:{PORT} в браузере.")
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        timeout_graceful_shutdown=8,
    )
