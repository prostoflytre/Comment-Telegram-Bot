"""Скачивание и подготовка медиа: фото, музыка, голосовые, видео и документы."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import Message

from config import Settings
from deepseek import DeepSeekClient, DeepSeekError, ImageAttachment
from text_utils import clip, format_duration

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi"}
AUDIO_SUFFIXES = {".mp3", ".m4a", ".ogg", ".opus", ".oga", ".wav", ".flac", ".aac"}

MIME_SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
}

# Ограничения DeepSeek Vision: до 32 МБ на изображение и 48 МиБ на тело запроса.
# Оставляем запас на base64-инфляцию (4/3) и текст: 30 МБ исходных байт ~ 40 МБ base64.
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_IMAGE_BYTES = 30 * 1024 * 1024


class MediaError(Exception):
    """Ошибка обработки медиа. user_message можно показать пользователю."""

    user_message = "Не удалось обработать медиа."

    def __init__(self, message: str, user_message: str | None = None) -> None:
        super().__init__(message)
        if user_message:
            self.user_message = user_message


class MediaTooLargeError(MediaError):
    user_message = "Файл слишком большой для обработки."


class MediaTooLongError(MediaError):
    user_message = "Медиа слишком длинное для обработки."


class MediaProcessingError(MediaError):
    user_message = "Не удалось обработать этот файл."


class FFmpegMissingError(MediaProcessingError):
    user_message = "Не удалось обработать медиа на сервере."


@dataclass(slots=True)
class MediaInfo:
    duration: float
    width: int | None
    height: int | None
    fps: float | None
    has_audio: bool
    has_video: bool


@dataclass(slots=True)
class MediaBundle:
    images: list[ImageAttachment] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    has_text: bool = False
    has_supported_media: bool = False
    has_unsupported: bool = False
    media_count: int = 0
    total_image_bytes: int = 0

    def add_note(self, note: str) -> None:
        if note.strip():
            self.notes.append(note.strip())

    def next_media_label(self, kind: str) -> str:
        self.media_count += 1
        return f"{kind} {self.media_count}"

    def add_image(self, image: ImageAttachment, max_total_bytes: int) -> bool:
        """Добавляет изображение с учётом лимитов DeepSeek на размер вложений."""
        if len(self.images) >= 50:
            return False
        size = len(image.data)
        if size > MAX_IMAGE_BYTES or self.total_image_bytes + size > max_total_bytes:
            return False
        self.images.append(image)
        self.total_image_bytes += size
        return True


@dataclass(slots=True)
class _Budget:
    max_images: int
    max_duration: float
    max_total_duration: float
    total_duration: float = 0.0
    images: int = 0

    def take_image_slot(self) -> bool:
        if self.images >= self.max_images:
            return False
        self.images += 1
        return True

    def check_duration(self, duration: float) -> None:
        if duration <= 0:
            return
        if duration > self.max_duration:
            raise MediaTooLongError(
                f"длительность {duration:.1f} с больше лимита {self.max_duration:.0f} с",
                f"Медиа длиннее {format_duration(self.max_duration)}.",
            )
        if self.total_duration + duration > self.max_total_duration:
            raise MediaTooLongError(
                "суммарная длительность медиа в сообщении превышает лимит",
                "Суммарная длительность медиа слишком большая.",
            )

    def add_duration(self, duration: float) -> None:
        if duration > 0:
            self.total_duration += duration


def _resolve_binary(value: str, name: str) -> str | None:
    if value:
        path = Path(value).expanduser()
        if path.is_file():
            return str(path)
        if path.is_dir():
            for candidate in (path / f"{name}.exe", path / name):
                if candidate.is_file():
                    return str(candidate)
        found = shutil.which(value)
        if found:
            return found
    return shutil.which(name)


def _resolve_ffprobe(value: str, ffmpeg_path: str | None) -> str | None:
    if value and value != "ffprobe":
        resolved = _resolve_binary(value, "ffprobe")
        if resolved:
            return resolved
    if ffmpeg_path:
        sibling = Path(ffmpeg_path).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.is_file():
            return str(sibling)
    return shutil.which("ffprobe")


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_fraction(value: Any) -> float | None:
    if not value:
        return None
    try:
        text = str(value)
        if "/" in text:
            numerator, denominator = text.split("/", 1)
            denominator_value = float(denominator)
            return float(numerator) / denominator_value if denominator_value else None
        return float(text)
    except (ValueError, ZeroDivisionError):
        return None


def _read_head(path: Path, size: int = 32) -> bytes:
    with path.open("rb") as file:
        return file.read(size)


def detect_image_mime(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _safe_suffix(suffix: str | None, fallback: str) -> str:
    if not suffix:
        return fallback
    suffix = suffix.lower().strip()
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    if len(suffix) > 12 or not all(char.isalnum() or char == "." for char in suffix):
        return fallback
    return suffix


def _suffix_from_mime(mime: str | None) -> str | None:
    if not mime:
        return None
    return MIME_SUFFIXES.get(mime.lower())


def _short_name(name: str, limit: int = 80) -> str:
    clean = Path(name).name if name else "файл"
    return clean if len(clean) <= limit else f"{clean[: limit - 1]}…"


def _message_text(message: Message) -> str:
    return (message.text or message.caption or "").strip()


class FFmpeg:
    """Обёртка над ffmpeg/ffprobe с асинхронным запуском."""

    def __init__(self, settings: Settings) -> None:
        self.ffmpeg = _resolve_binary(settings.ffmpeg_path, "ffmpeg")
        self.ffprobe = _resolve_ffprobe(settings.ffprobe_path, self.ffmpeg)

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg and self.ffprobe)

    def describe(self) -> str:
        if self.available:
            return f"ffmpeg={self.ffmpeg}, ffprobe={self.ffprobe}"
        if self.ffmpeg:
            return f"ffmpeg={self.ffmpeg}, ffprobe не найден"
        return "ffmpeg не найден"

    async def _run(self, args: Sequence[str], timeout: float = 300.0) -> tuple[bytes, bytes]:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.communicate()
            raise MediaProcessingError(f"ffmpeg не уложился в {timeout:.0f} с") from exc
        if process.returncode != 0:
            error = stderr.decode("utf-8", "replace").strip()[-2000:]
            raise MediaProcessingError(f"ffmpeg завершился с кодом {process.returncode}: {error}")
        return stdout, stderr

    async def probe(self, path: Path) -> MediaInfo:
        if not self.ffprobe:
            raise FFmpegMissingError("ffprobe не найден")
        command = [
            self.ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        stdout, _ = await self._run(command, timeout=60)
        try:
            data = json.loads(stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise MediaProcessingError("Не удалось разобрать ответ ffprobe") from exc

        streams = data.get("streams") or []
        format_info = data.get("format") or {}
        video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
        audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)

        duration = _to_float(format_info.get("duration"))
        if duration <= 0 and video:
            duration = _to_float(video.get("duration"))
        if duration <= 0 and audio:
            duration = _to_float(audio.get("duration"))

        width = int(video["width"]) if video and video.get("width") else None
        height = int(video["height"]) if video and video.get("height") else None
        fps = _parse_fraction(video.get("r_frame_rate")) if video else None

        return MediaInfo(
            duration=max(duration, 0.0),
            width=width,
            height=height,
            fps=fps,
            has_audio=audio is not None,
            has_video=video is not None,
        )

    async def extract_audio_chunks(
        self, input_path: Path, out_dir: Path, chunk_seconds: int
    ) -> list[Path]:
        if not self.ffmpeg:
            raise FFmpegMissingError("ffmpeg не найден")
        out_dir.mkdir(parents=True, exist_ok=True)
        pattern = out_dir / "audio_%03d.wav"
        command = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(input_path),
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            "-f",
            "segment",
            "-segment_time",
            str(chunk_seconds),
            "-reset_timestamps",
            "1",
            str(pattern),
        ]
        await self._run(command, timeout=600)
        chunks = sorted(out_dir.glob("audio_*.wav"))
        if not chunks:
            raise MediaProcessingError("Не удалось извлечь аудио из файла")
        return chunks

    async def extract_video_frames(
        self, input_path: Path, out_dir: Path, duration: float, count: int
    ) -> list[Path]:
        if not self.ffmpeg:
            raise FFmpegMissingError("ffmpeg не найден")
        out_dir.mkdir(parents=True, exist_ok=True)
        duration = max(duration, 0.1)
        fps = max(count / duration, 0.001)
        pattern = out_dir / "frame_%03d.jpg"
        command = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(input_path),
            "-vf",
            f"fps={fps:.6f},scale=1280:-2",
            "-frames:v",
            str(count),
            "-q:v",
            "3",
            str(pattern),
        ]
        await self._run(command, timeout=300)
        frames = sorted(out_dir.glob("frame_*.jpg"))
        if not frames:
            raise MediaProcessingError("Не удалось извлечь кадры из видео")
        return frames

    async def convert_to_jpeg(self, input_path: Path, output_path: Path) -> None:
        if not self.ffmpeg:
            raise FFmpegMissingError("ffmpeg не найден")
        command = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(input_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(output_path),
        ]
        await self._run(command, timeout=120)
        if not output_path.is_file():
            raise MediaProcessingError("Не удалось конвертировать изображение")


class MediaProcessor:
    def __init__(
        self,
        bot: Bot,
        settings: Settings,
        ffmpeg: FFmpeg,
        deepseek: DeepSeekClient,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.ffmpeg = ffmpeg
        self.deepseek = deepseek

    async def process_batch(self, messages: Sequence[Message], tmpdir: Path) -> MediaBundle:
        bundle = MediaBundle()
        budget = _Budget(
            max_images=self.settings.max_images_per_request,
            max_duration=float(self.settings.max_media_duration_seconds),
            max_total_duration=float(self.settings.max_total_media_duration_seconds),
        )

        for message in messages:
            if _message_text(message):
                bundle.has_text = True
            try:
                await self._process_message(message, tmpdir, bundle, budget)
            except (MediaError, DeepSeekError) as exc:
                logger.warning("Медиа не обработано: %s", exc)
                bundle.add_note(f"Медиа не обработано: {exc.user_message}")
                bundle.has_unsupported = True
            except Exception:
                logger.exception("Неожиданная ошибка при обработке медиа")
                bundle.add_note("Медиа не обработано из-за внутренней ошибки.")
                bundle.has_unsupported = True

        return bundle

    async def _process_message(
        self, message: Message, tmpdir: Path, bundle: MediaBundle, budget: _Budget
    ) -> None:
        if message.photo:
            await self._process_photo(message, tmpdir, bundle, budget)
        elif message.video:
            await self._process_video(message.video, "Видео", tmpdir, bundle, budget)
        elif message.video_note:
            await self._process_video(message.video_note, "Видеосообщение", tmpdir, bundle, budget)
        elif message.animation:
            await self._process_video(message.animation, "Анимация", tmpdir, bundle, budget)
        elif message.audio:
            await self._process_audio(message.audio, "Аудио", tmpdir, bundle, budget)
        elif message.voice:
            await self._process_audio(message.voice, "Голосовое сообщение", tmpdir, bundle, budget)
        elif message.document:
            await self._process_document(message, tmpdir, bundle, budget)
        elif message.sticker:
            bundle.has_unsupported = True
            bundle.add_note("Стикер: этот тип медиа не поддерживается.")
        elif message.text:
            return
        else:
            bundle.has_unsupported = True
            bundle.add_note("Этот тип сообщения не поддерживается.")

    async def _process_photo(
        self, message: Message, tmpdir: Path, bundle: MediaBundle, budget: _Budget
    ) -> None:
        bundle.has_supported_media = True
        photo = message.photo[-1]
        if not budget.take_image_slot():
            bundle.add_note("Изображение пропущено: превышен лимит изображений в запросе.")
            return
        try:
            path = await self._download(photo.file_id, tmpdir, "photo", ".jpg", photo.file_size)
            image = await self._load_image(path, self.settings.image_detail)
            if not bundle.add_image(image, MAX_TOTAL_IMAGE_BYTES):
                bundle.add_note("Изображение пропущено: превышен допустимый размер вложений.")
                return
            bundle.add_note(f"Изображение {len(bundle.images)}: {photo.width}×{photo.height} px.")
        except MediaError as exc:
            self._add_error(bundle, "Изображение", exc)

    async def _process_image_document(
        self,
        document: Any,
        name: str,
        suffix: str,
        tmpdir: Path,
        bundle: MediaBundle,
        budget: _Budget,
    ) -> None:
        bundle.has_supported_media = True
        if not budget.take_image_slot():
            bundle.add_note("Изображение пропущено: превышен лимит изображений в запросе.")
            return
        try:
            path = await self._download(
                document.file_id,
                tmpdir,
                "image",
                suffix or ".img",
                document.file_size,
            )
            image = await self._load_image(path, self.settings.image_detail)
            if not bundle.add_image(image, MAX_TOTAL_IMAGE_BYTES):
                bundle.add_note("Изображение пропущено: превышен допустимый размер вложений.")
                return
            bundle.add_note(f"Изображение {len(bundle.images)}: файл {_short_name(name)}.")
        except MediaError as exc:
            self._add_error(bundle, "Изображение", exc)

    async def _process_document(
        self, message: Message, tmpdir: Path, bundle: MediaBundle, budget: _Budget
    ) -> None:
        document = message.document
        if document is None:
            return
        name = document.file_name or "файл"
        mime = (document.mime_type or "").lower()
        suffix = _safe_suffix(Path(name).suffix.lower(), "") if name else ""
        if mime.startswith("image/") or suffix in IMAGE_SUFFIXES:
            await self._process_image_document(document, name, suffix, tmpdir, bundle, budget)
        elif mime.startswith("video/") or suffix in VIDEO_SUFFIXES:
            await self._process_video(document, f"Видео ({_short_name(name)})", tmpdir, bundle, budget)
        elif mime.startswith("audio/") or suffix in AUDIO_SUFFIXES:
            await self._process_audio(document, "Аудио", tmpdir, bundle, budget)
        else:
            bundle.has_unsupported = True
            bundle.add_note(f"Файл {_short_name(name)} ({mime or 'неизвестный тип'}): не поддерживается.")

    async def _process_video(
        self,
        media: Any,
        kind: str,
        tmpdir: Path,
        bundle: MediaBundle,
        budget: _Budget,
    ) -> None:
        bundle.has_supported_media = True
        label = bundle.next_media_label(kind)
        duration_hint = _to_float(getattr(media, "duration", 0))
        if duration_hint:
            try:
                budget.check_duration(duration_hint)
            except MediaError as exc:
                self._add_error(bundle, label, exc)
                return

        file_name = getattr(media, "file_name", None) or ""
        suffix = _safe_suffix(
            Path(file_name).suffix.lower() or _suffix_from_mime(getattr(media, "mime_type", None)),
            ".mp4",
        )
        try:
            path = await self._download(
                media.file_id,
                tmpdir,
                "video",
                suffix,
                getattr(media, "file_size", None),
            )
            info = await self.ffmpeg.probe(path)
            duration = info.duration or duration_hint
            budget.check_duration(duration)

            transcript = ""
            audio_error: str | None = None
            if info.has_audio:
                try:
                    chunks = await self.ffmpeg.extract_audio_chunks(
                        path,
                        tmpdir / f"audio_{uuid.uuid4().hex}",
                        self.settings.asr_chunk_seconds,
                    )
                    transcript = await self.deepseek.transcribe_paths(chunks)
                except (MediaError, DeepSeekError) as exc:
                    audio_error = exc.user_message
                    logger.warning("%s: не удалось обработать звук: %s", label, exc)

            frames: list[Path] = []
            frames_error: str | None = None
            if info.has_video:
                try:
                    frames = await self.ffmpeg.extract_video_frames(
                        path,
                        tmpdir / f"frames_{uuid.uuid4().hex}",
                        duration,
                        self.settings.video_frames,
                    )
                except MediaError as exc:
                    frames_error = exc.user_message
                    logger.warning("%s: не удалось извлечь кадры: %s", label, exc)

            added_frames = 0
            for frame in frames:
                if not budget.take_image_slot():
                    break
                data = await asyncio.to_thread(frame.read_bytes)
                if not bundle.add_image(
                    ImageAttachment(
                        data=data,
                        mime="image/jpeg",
                        detail=self.settings.video_frame_detail,
                    ),
                    MAX_TOTAL_IMAGE_BYTES,
                ):
                    break
                added_frames += 1

            budget.add_duration(duration)
            width = info.width or getattr(media, "width", None) or getattr(media, "length", None)
            height = info.height or getattr(media, "height", None) or getattr(media, "length", None)
            size = f", {width}×{height}" if width and height else ""
            note = f"{label}: {format_duration(duration)}{size}."
            if info.has_audio:
                if transcript:
                    note += "\nТранскрипция речи/звука:\n" + clip(
                        transcript, self.settings.max_transcript_chars
                    )
                elif audio_error:
                    note += f"\nНе удалось распознать звук: {audio_error}"
                else:
                    note += "\nТранскрипция речи/звука: речь не распознана."
            else:
                note += "\nЗвуковая дорожка отсутствует."
            if added_frames:
                note += f"\nКадры видео приложены ({added_frames} шт.)."
            elif frames_error:
                note += f"\nНе удалось извлечь кадры: {frames_error}"
            if added_frames < len(frames):
                note += "\nЧасть кадров пропущена из-за лимита изображений."
            note += (
                "\nДоступны только кадры и текстовая транскрипция; "
                "музыка и интонации не анализируются."
            )
            bundle.add_note(note)
        except (MediaError, DeepSeekError) as exc:
            self._add_error(bundle, label, exc)

    async def _process_audio(
        self,
        media: Any,
        kind: str,
        tmpdir: Path,
        bundle: MediaBundle,
        budget: _Budget,
    ) -> None:
        bundle.has_supported_media = True
        label = bundle.next_media_label(kind)
        duration_hint = _to_float(getattr(media, "duration", 0))
        if duration_hint:
            try:
                budget.check_duration(duration_hint)
            except MediaError as exc:
                self._add_error(bundle, label, exc)
                return

        file_name = getattr(media, "file_name", None) or ""
        suffix = _safe_suffix(
            Path(file_name).suffix.lower() or _suffix_from_mime(getattr(media, "mime_type", None)),
            ".mp3",
        )
        file_size = int(getattr(media, "file_size", 0) or 0)
        try:
            path = await self._download(media.file_id, tmpdir, "audio", suffix, file_size)
            transcript = ""
            if self.ffmpeg.available:
                chunks = await self.ffmpeg.extract_audio_chunks(
                    path,
                    tmpdir / f"audio_{uuid.uuid4().hex}",
                    self.settings.asr_chunk_seconds,
                )
                transcript = await self.deepseek.transcribe_paths(chunks)
            elif suffix in {".ogg", ".opus", ".oga", ".wav"} and duration_hint <= 120 and file_size <= 8 * 1024 * 1024:
                transcript = await self.deepseek.transcribe_file(path)
            else:
                raise FFmpegMissingError(
                    "для этого аудио нужен ffmpeg",
                    "Не удалось обработать аудио на сервере.",
                )

            budget.add_duration(duration_hint)
            title = (getattr(media, "title", None) or "").strip()
            performer = (getattr(media, "performer", None) or "").strip()
            header = f"{label}:"
            if title or performer:
                header += f" «{title or 'без названия'}»"
                if performer:
                    header += f" — {performer}"
            if duration_hint:
                header += f", {format_duration(duration_hint)}"
            if file_name:
                header += f", файл {_short_name(file_name)}"
            header += "."
            if transcript:
                header += "\nТранскрипция вокала/речи:\n" + clip(
                    transcript, self.settings.max_transcript_chars
                )
            else:
                header += (
                    "\nТранскрипция вокала/речи: не распознана "
                    "(возможно, инструментальная музыка или тишина)."
                )
            header += (
                "\nПримечание: доступна только текстовая транскрипция; "
                "мелодия и аранжировка не анализируются."
            )
            bundle.add_note(header)
        except (MediaError, DeepSeekError) as exc:
            self._add_error(bundle, label, exc)

    async def _load_image(self, path: Path, detail: str) -> ImageAttachment:
        head = await asyncio.to_thread(_read_head, path)
        mime = detect_image_mime(head)
        if mime is None:
            converted = path.with_name(f"{path.stem}_converted.jpg")
            await self.ffmpeg.convert_to_jpeg(path, converted)
            path = converted
            mime = "image/jpeg"
        data = await asyncio.to_thread(path.read_bytes)
        return ImageAttachment(data=data, mime=mime, detail=detail)

    async def _download(
        self,
        file_id: str,
        tmpdir: Path,
        prefix: str,
        suffix: str,
        declared_size: int | None = None,
    ) -> Path:
        if declared_size and declared_size > self.settings.max_download_bytes:
            raise MediaTooLargeError(
                f"размер {declared_size} больше лимита {self.settings.max_download_bytes}",
                f"Файл больше {self.settings.max_download_mb} МБ.",
            )
        suffix = _safe_suffix(suffix, ".bin")
        destination = tmpdir / f"{prefix}_{uuid.uuid4().hex}{suffix}"

        try:
            telegram_file = await self.bot.get_file(file_id)
        except TelegramBadRequest as exc:
            if "too big" in str(exc).lower():
                raise MediaTooLargeError(
                    str(exc), f"Файл больше {self.settings.max_download_mb} МБ."
                ) from exc
            raise MediaProcessingError(f"Telegram не отдал файл: {exc}") from exc
        except TelegramAPIError as exc:
            raise MediaProcessingError(f"Telegram не отдал файл: {exc}") from exc

        if telegram_file.file_size and telegram_file.file_size > self.settings.max_download_bytes:
            raise MediaTooLargeError(
                f"размер файла {telegram_file.file_size} больше лимита",
                f"Файл больше {self.settings.max_download_mb} МБ.",
            )
        if not telegram_file.file_path:
            raise MediaProcessingError("Telegram не вернул путь к файлу")

        try:
            await self.bot.download_file(
                telegram_file.file_path,
                destination=destination,
                timeout=120,
            )
        except TelegramBadRequest as exc:
            if "too big" in str(exc).lower():
                raise MediaTooLargeError(
                    str(exc), f"Файл больше {self.settings.max_download_mb} МБ."
                ) from exc
            raise MediaProcessingError(f"Не удалось скачать файл: {exc}") from exc
        except TelegramAPIError as exc:
            raise MediaProcessingError(f"Не удалось скачать файл: {exc}") from exc

        if not destination.is_file():
            raise MediaProcessingError("Файл не скачался")
        if destination.stat().st_size > self.settings.max_download_bytes:
            destination.unlink(missing_ok=True)
            raise MediaTooLargeError(
                "скачанный файл больше лимита",
                f"Файл больше {self.settings.max_download_mb} МБ.",
            )
        return destination

    @staticmethod
    def _add_error(bundle: MediaBundle, label: str, error: MediaError | DeepSeekError) -> None:
        logger.warning("%s: %s", label, error)
        bundle.has_unsupported = True
        bundle.add_note(f"{label}: не удалось обработать. {error.user_message}")
