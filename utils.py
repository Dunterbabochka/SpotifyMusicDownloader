"""Shared validation, filename and URL helpers."""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

SPOTIFY_URL_RE = re.compile(
    r"https://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/)?"
    r"(track|playlist|album)/([a-z0-9]{22})/?(?:[?#][^\s]*)?",
    re.IGNORECASE | re.ASCII,
)
SPOTIFY_URI_RE = re.compile(
    r"spotify:(track|playlist|album):([a-z0-9]{22})", re.IGNORECASE | re.ASCII
)


def sanitize_filename(name: str, max_length: int = 180) -> str:
    """Create a Windows-safe, non-empty filename without an extension."""
    normalized = unicodedata.normalize("NFC", str(name))
    normalized = re.sub(r"[\x00-\x1f<>:\"/\\|?*]", "_", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" .")
    if not normalized:
        normalized = "track"

    stem = normalized.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        normalized = f"_{normalized}"

    if len(normalized) > max_length:
        normalized = normalized[:max_length].rstrip(" .")
    return normalized or "track"


def sanitize_search_query(text: str) -> str:
    """Normalize user/Spotify metadata for an external audio search."""
    text = unicodedata.normalize("NFKC", str(text))
    text = re.sub(r"[(){}\[\]<>\"',;:!@#$%^&*+=|~`/\\]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_duration_str(dur_str: str) -> int:
    """Parse ``MM:SS`` or ``HH:MM:SS`` into seconds."""
    parts = dur_str.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except (TypeError, ValueError):
        return 0
    return 0


def validate_spotify_url(url: str) -> str:
    """Return a normalized supported Spotify URL or raise ``ValueError``."""
    normalized = str(url).strip()
    match = SPOTIFY_URL_RE.fullmatch(normalized) or SPOTIFY_URI_RE.fullmatch(normalized)
    if not match:
        raise ValueError("Нужна полная ссылка или URI Spotify на трек, альбом или плейлист.")
    kind, identifier = match.groups()
    return f"https://open.spotify.com/{kind.lower()}/{identifier}"


def safe_child_path(base: Path, relative: str) -> Path:
    """Resolve a user-controlled child path and prevent directory traversal."""
    if not relative or "\x00" in relative:
        raise ValueError("Некорректное имя файла.")

    base_resolved = base.resolve()
    candidate = (base_resolved / relative).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError("Путь выходит за пределы папки загрузок.")
    return candidate


def unique_path(path: Path) -> Path:
    """Return ``path`` or an unused ``name (N).ext`` sibling."""
    if not path.exists():
        return path
    for index in range(2, 10_000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("Не удалось подобрать свободное имя файла.")


def validate_public_download_url(url: str) -> str:
    """Allow public HTTP(S) URLs while rejecting local-network SSRF targets."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Разрешены только публичные HTTP/HTTPS-ссылки.")
    if parsed.username or parsed.password:
        raise ValueError("URL с логином или паролем не поддерживается.")

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Локальные адреса запрещены.")

    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as exc:
        raise ValueError("Не удалось определить адрес сервера.") from exc

    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError("Адреса локальной и служебной сети запрещены.")
    return parsed.geturl()


def render_output_name(template: str, track: object) -> str:
    """Render a small spotDL-inspired output template safely."""
    values = {
        "title": getattr(track, "title", "Unknown"),
        "artist": getattr(track, "artist", "Unknown"),
        "artists": getattr(track, "artist", "Unknown"),
        "album": getattr(track, "album", ""),
        "track-id": getattr(track, "id", ""),
        "track-number": getattr(track, "track_number", None) or "",
        "disc-number": getattr(track, "disc_number", None) or "",
        "year": str(getattr(track, "release_date", "") or "")[:4],
    }
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace(f"{{{key}}}", str(value))
    rendered = re.sub(r"\{[^{}]+\}", "", rendered)
    return sanitize_filename(rendered)
