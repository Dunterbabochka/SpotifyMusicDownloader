"""Name search on Spotify's public, JavaScript-rendered playlist results page."""

from __future__ import annotations

import threading
from urllib.parse import quote

from bs4 import BeautifulSoup

from utils import validate_spotify_url

# Don't launch a new browser per keystroke or stack up processes on repeated Enter.
_browser_slot = threading.BoundedSemaphore(1)
_SELECTOR = 'main a[href^="/playlist/"]'


def parse_search_results(html: str) -> list[dict[str, str]]:
    results: dict[str, dict[str, str]] = {}
    for link in BeautifulSoup(html, "html.parser").select(_SELECTOR):
        name = link.get_text(" ", strip=True)
        if not name:
            continue
        try:
            url = validate_spotify_url("https://open.spotify.com" + link["href"])
        except ValueError:
            continue
        subtitle = link.parent.select_one('[data-encore-id="cardSubtitle"]')
        results.setdefault(
            url,
            {
                "url": url,
                "playlist_name": name,
                "playlist_owner": subtitle.get_text(" ", strip=True) if subtitle else "",
            },
        )
        if len(results) >= 12:
            break
    return list(results.values())


def search_playlists(query: str) -> list[dict[str, str]]:
    from playwright.sync_api import Error, sync_playwright

    if not _browser_slot.acquire(blocking=False):
        raise RuntimeError("Поиск уже выполняется.")
    try:
        # Each search uses a temporary browser profile without user cookies.
        with sync_playwright() as pw:
            for channel in ("chrome", "msedge", None):
                try:
                    browser = pw.chromium.launch(channel=channel, headless=True, timeout=4500)
                    break
                except Error:
                    if channel is None:
                        raise
            try:
                page = browser.new_page()
                page.route(
                    "**/*",
                    lambda route: (
                        route.abort()
                        if route.request.resource_type in {"image", "media", "font"}
                        else route.continue_()
                    ),
                )
                page.goto(
                    "https://open.spotify.com/search/" + quote(query, safe="") + "/playlists",
                    wait_until="domcontentloaded",
                    timeout=9000,
                )
                page.locator(_SELECTOR).first.wait_for(state="attached", timeout=9000)
                return parse_search_results(page.content())
            finally:
                browser.close()
    finally:
        _browser_slot.release()
