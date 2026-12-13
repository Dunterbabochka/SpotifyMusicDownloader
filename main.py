"""Spotify Music Downloader entry point."""

import logging
import sys
import webbrowser
from socket import socket

import uvicorn
from fastapi.staticfiles import StaticFiles

import api  # noqa: F401  — registers API routes
from config import HOST, PORT, STATIC_DIR, app

# Mount after API routes so the root static route cannot shadow them.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


class BrowserOpeningServer(uvicorn.Server):
    async def startup(self, sockets: list[socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and getattr(sys, "frozen", False):
            try:
                webbrowser.open(f"http://localhost:{PORT}", new=2)
            except (OSError, webbrowser.Error):
                logging.getLogger(__name__).warning("Не удалось открыть браузер автоматически.")


if __name__ == "__main__":
    print("Spotify Music Downloader")
    print(f"   Откройте http://localhost:{PORT} в браузере.")
    server = BrowserOpeningServer(
        uvicorn.Config(app, host=HOST, port=PORT, timeout_graceful_shutdown=8)
    )
    server.run()
