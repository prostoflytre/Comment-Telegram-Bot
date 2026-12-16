"""Конфигурация бота: читается из .env и переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


class ConfigError(ValueError):
    """Неверная или неполная конфигурация."""


def _get(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if value is None:
        raise ConfigError(f"Не задана обязательная переменная окружения {name}")
    return value.strip()


def _get_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = _get(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} должно быть целым числом, получено: {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} должно быть в диапазоне {minimum}..{maximum}, получено: {value}")
    return value


def _get_float(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = _get(name, str(default))
    try:
        value = float(raw.replace(",", "."))
    except ValueError as exc:
        raise ConfigError(f"{name} должно быть числом, получено: {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} должно быть в диапазоне {minimum}..{maximum}, получено: {value}")
    return value


def _get_choice(name: str, default: str, choices: set[str]) -> str:
    value = _get(name, default).lower()
    if value not in choices:
        raise ConfigError(f"{name} должно быть одним из {sorted(choices)}, получено: {value!r}")
    return value


def _get_bool(name: str, default: bool) -> bool:
    raw = _get(name, "true" if default else "false").lower()
    if raw in {"1", "true", "yes", "on", "да"}:
        return True
    if raw in {"0", "false", "no", "off", "нет"}:
        return False
    raise ConfigError(f"{name} должно быть true или false, получено: {raw!r}")


def _get_list(name: str, default: str = "") -> list[str]:
    raw = _get(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _get_int_set(name: str) -> frozenset[int]:
    result: set[int] = set()
    for part in _get_list(name):
        try:
            result.add(int(part))
        except ValueError as exc:
            raise ConfigError(f"{name}: {part!r} не является ID чата") from exc
    return frozenset(result)


def _get_owner_ids() -> frozenset[int]:
    """OWNER_IDS (список через запятую) или устаревший OWNER_ID (один ID)."""
    raw = _get("OWNER_IDS", "").strip()
    source = "OWNER_IDS"
    if not raw:
        raw = _get("OWNER_ID", "898012957").strip() or "898012957"
        source = "OWNER_ID"
    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise ConfigError(f"{source}: {part!r} не является ID пользователя") from exc
        if value <= 0:
            raise ConfigError(f"{source}: ID пользователя должен быть положительным, получено {value}")
        result.add(value)
    if not result:
        raise ConfigError(
            "Не задан OWNER_IDS. Укажите ID пользователей через запятую, например OWNER_IDS=898012957,123456789"
        )
    return frozenset(result)


@dataclass(frozen=True, slots=True)
class Settings:
    telegram_bot_token: str
    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    deepseek_thinking: str
    deepseek_reasoning_effort: str
    max_output_tokens: int
    temperature: float

    system_prompt_file: Path
    owner_ids: frozenset[int]
    allow_anonymous_admin: bool
    trigger_mode: str
    allowed_chat_types: frozenset[str]
    allowed_chat_ids: frozenset[int]

    max_concurrent: int
    max_download_mb: int
    max_media_duration_seconds: int
    max_total_media_duration_seconds: int
    video_frames: int
    video_frame_detail: str
    image_detail: str
    max_images_per_request: int
    asr_chunk_seconds: int

    ffmpeg_path: str
    ffprobe_path: str
    album_wait_seconds: float
    max_context_chars: int
    max_transcript_chars: int
    error_cooldown_seconds: int
    log_level: str

    @property
    def max_download_bytes(self) -> int:
        return self.max_download_mb * 1024 * 1024


def load_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env", override=False)

    token = _get("TELEGRAM_BOT_TOKEN", "")
    api_key = _get("DEEPSEEK_API_KEY", "")
    if not token:
        raise ConfigError(
            "Не задан TELEGRAM_BOT_TOKEN. Скопируйте .env.example в .env и укажите токен от @BotFather."
        )
    if not api_key:
        raise ConfigError(
            "Не задан DEEPSEEK_API_KEY. Скопируйте .env.example в .env и укажите ключ с platform.deepseek.com."
        )

    prompt_file = Path(_get("SYSTEM_PROMPT_FILE", "system_prompt.txt")).expanduser()
    if not prompt_file.is_absolute():
        prompt_file = BASE_DIR / prompt_file

    allowed_types = frozenset(
        part.lower() for part in _get_list("ALLOWED_CHAT_TYPES", "group,supergroup")
    )
    valid_types = {"private", "group", "supergroup"}
    unknown_types = allowed_types - valid_types
    if unknown_types:
        raise ConfigError(
            f"ALLOWED_CHAT_TYPES содержит неизвестные типы: {', '.join(sorted(unknown_types))}. "
            f"Допустимо: {', '.join(sorted(valid_types))}"
        )

    log_level = _get("LOG_LEVEL", "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(
            f"LOG_LEVEL должно быть одним из DEBUG, INFO, WARNING, ERROR, CRITICAL, "
            f"получено: {log_level!r}"
        )

    settings = Settings(
        telegram_bot_token=token,
        deepseek_api_key=api_key,
        deepseek_base_url=_get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
        deepseek_model=_get("DEEPSEEK_MODEL", "deepseek-flash"),
        deepseek_thinking=_get_choice("DEEPSEEK_THINKING", "disabled", {"enabled", "disabled"}),
        deepseek_reasoning_effort=_get_choice(
            "DEEPSEEK_REASONING_EFFORT", "low", {"low", "high", "max"}
        ),
        max_output_tokens=_get_int("MAX_OUTPUT_TOKENS", 1500, 1, 393_216),
        temperature=_get_float("TEMPERATURE", 2.0, 0.0, 2.0),
        system_prompt_file=prompt_file,
        owner_ids=_get_owner_ids(),
        allow_anonymous_admin=_get_bool("ALLOW_ANONYMOUS_ADMIN", True),
        trigger_mode=_get_choice(
            "TRIGGER_MODE", "all", {"all", "mention", "reply", "mention_or_reply"}
        ),
        allowed_chat_types=allowed_types,
        allowed_chat_ids=_get_int_set("ALLOWED_CHAT_IDS"),
        max_concurrent=_get_int("MAX_CONCURRENT", 4, 1, 32),
        max_download_mb=_get_int("MAX_DOWNLOAD_MB", 20, 1, 2000),
        max_media_duration_seconds=_get_int("MAX_MEDIA_DURATION_SECONDS", 1800, 10, 86_400),
        max_total_media_duration_seconds=_get_int(
            "MAX_TOTAL_MEDIA_DURATION_SECONDS", 1800, 10, 86_400
        ),
        video_frames=_get_int("VIDEO_FRAMES", 6, 1, 12),
        video_frame_detail=_get_choice(
            "VIDEO_FRAME_DETAIL", "low", {"low", "high", "original", "auto"}
        ),
        image_detail=_get_choice("IMAGE_DETAIL", "auto", {"low", "high", "original", "auto"}),
        max_images_per_request=_get_int("MAX_IMAGES_PER_REQUEST", 12, 1, 50),
        asr_chunk_seconds=_get_int("ASR_CHUNK_SECONDS", 110, 10, 120),
        ffmpeg_path=_get("FFMPEG_PATH", "ffmpeg"),
        ffprobe_path=_get("FFPROBE_PATH", "ffprobe"),
        album_wait_seconds=_get_float("ALBUM_WAIT_SECONDS", 1.2, 0.3, 5.0),
        max_context_chars=_get_int("MAX_CONTEXT_CHARS", 6000, 500, 100_000),
        max_transcript_chars=_get_int("MAX_TRANSCRIPT_CHARS", 6000, 500, 100_000),
        error_cooldown_seconds=_get_int("ERROR_COOLDOWN_SECONDS", 60, 0, 3600),
        log_level=log_level,
    )
    return settings
