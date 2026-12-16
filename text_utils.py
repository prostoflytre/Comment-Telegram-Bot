"""Утилиты для текста: UTF-16-длина, нарезка длинных ответов, обрезка контекста."""

from __future__ import annotations

import math


def utf16_len(text: str) -> int:
    """Длина строки в UTF-16 code units — так Telegram считает лимит сообщения."""
    return len(text.encode("utf-16-le")) // 2


def _char_utf16_len(char: str) -> int:
    return 2 if ord(char) > 0xFFFF else 1


def _hard_split(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for char in text:
        char_len = _char_utf16_len(char)
        if current and current_len + char_len > limit:
            chunks.append("".join(current))
            current = []
            current_len = 0
        current.append(char)
        current_len += char_len
    if current:
        chunks.append("".join(current))
    return chunks


def split_plain_text(text: str, limit: int = 3800) -> list[str]:
    """Режет текст на части не длиннее limit UTF-16 code units.

    Сначала старается резать по строкам, затем по словам, в крайнем случае — по символам.
    """
    if limit < 100:
        raise ValueError("limit слишком мал")

    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    if utf16_len(normalized) <= limit:
        return [normalized]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            chunk = "".join(current).strip()
            if chunk:
                chunks.append(chunk)
        current = []
        current_len = 0

    for line in normalized.splitlines(keepends=True):
        line_len = utf16_len(line)
        if current and current_len + line_len > limit:
            flush()
        if line_len <= limit:
            current.append(line)
            current_len += line_len
            continue

        # Слишком длинная строка: режем по словам, затем при необходимости по символам.
        words = line.split(" ")
        for index, word in enumerate(words):
            piece = word + (" " if index < len(words) - 1 else "")
            piece_len = utf16_len(piece)
            if current and current_len + piece_len > limit:
                flush()
            if piece_len <= limit:
                current.append(piece)
                current_len += piece_len
            else:
                for sub in _hard_split(piece, limit):
                    if current and current_len + utf16_len(sub) > limit:
                        flush()
                    current.append(sub)
                    current_len += utf16_len(sub)
                    if current_len >= limit:
                        flush()

    flush()
    return chunks


def clip(text: str, limit: int) -> str:
    """Обрезает текст до limit символов, стараясь не рвать слово."""
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    for separator in ("\n", ". ", " "):
        position = cut.rfind(separator)
        if position > limit // 2:
            cut = cut[:position]
            break
    return cut.rstrip() + "\n… [обрезано]"


def format_duration(seconds: float | int | None) -> str:
    if not seconds or seconds < 0 or math.isnan(float(seconds)):
        return "0:00"
    total = int(round(float(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
