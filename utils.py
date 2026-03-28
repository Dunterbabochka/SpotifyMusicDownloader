"""
utils.py — Вспомогательные функции (санитизация строк, парсинг длительности).
"""

import re


def sanitize_filename(name: str) -> str:
    """Убирает запрещённые символы из имени файла."""
    return re.sub(r'[<>:"/\\|?*]', '_', name).strip()


def sanitize_search_query(text: str) -> str:
    """Очищает строку от спецсимволов для поиска на YouTube."""
    text = re.sub(r'[(){}\[\]<>"\',;:!@#$%^&*+=|~`/\\]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def parse_duration_str(dur_str: str) -> int:
    """Парсит строку вида '02:15' или '1:02:15' в секунды."""
    parts = dur_str.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        pass
    return 0
