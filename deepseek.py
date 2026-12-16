"""Клиент DeepSeek: чат с поддержкой изображений и распознавание речи (ASR)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import aiohttp

from config import Settings

logger = logging.getLogger(__name__)


class DeepSeekError(Exception):
    """Базовая ошибка DeepSeek. user_message можно показать пользователю."""

    user_message = "Не удалось получить ответ от ИИ. Попробуйте позже."


class DeepSeekAuthError(DeepSeekError):
    user_message = "ИИ временно недоступен: проблема с API-ключом."


class DeepSeekBalanceError(DeepSeekError):
    user_message = "ИИ временно недоступен: закончились средства на балансе."


class DeepSeekRateLimitError(DeepSeekError):
    user_message = "ИИ перегружен. Попробуйте позже."


class DeepSeekTimeoutError(DeepSeekError):
    user_message = "ИИ не ответил вовремя. Попробуйте позже."


class DeepSeekRequestError(DeepSeekError):
    user_message = "Не удалось обработать запрос. Попробуйте позже."


class DeepSeekContentBlockedError(DeepSeekError):
    user_message = "Не могу ответить на это сообщение."


@dataclass(slots=True, frozen=True)
class ImageAttachment:
    data: bytes
    mime: str = "image/jpeg"
    detail: str = "auto"


def _audio_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".ogg", ".opus", ".oga"}:
        return "audio/ogg"
    if suffix == ".wav":
        return "audio/wav"
    return "application/octet-stream"


class DeepSeekClient:
    """Небольшой async-клиент к OpenAI-совместимому API DeepSeek."""

    def __init__(self, session: aiohttp.ClientSession, settings: Settings) -> None:
        self.session = session
        self.model = settings.deepseek_model
        self.thinking = settings.deepseek_thinking
        self.reasoning_effort = settings.deepseek_reasoning_effort
        self.max_tokens = settings.max_output_tokens
        self.temperature = settings.temperature

        base = settings.deepseek_base_url.rstrip("/")
        self.chat_url = f"{base}/chat/completions"
        self.asr_url = f"{base}/tools/asr" if base.endswith("/v1") else f"{base}/v1/tools/asr"

        self.auth_headers = {
            "Authorization": f"Bearer {settings.deepseek_api_key}",
            "User-Agent": "tg-deepseek-comment-bot/1.0",
        }
        self.json_headers = {**self.auth_headers, "Content-Type": "application/json"}
        self.timeout = aiohttp.ClientTimeout(total=300, connect=15, sock_read=300)
        self.max_retries = 3

    # ------------------------------------------------------------------ HTTP

    @staticmethod
    def _extract_error(payload: Any, raw_text: str) -> str:
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message") or error.get("type")
                if message:
                    return str(message)
            elif isinstance(error, str) and error:
                return error
            message = payload.get("message")
            if message:
                return str(message)
        return (raw_text or "пустой ответ").strip()[:500]

    @staticmethod
    def _retry_delay(response: aiohttp.ClientResponse, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(max(float(retry_after), 0.5), 30.0)
            except ValueError:
                pass
        return min(1.5 * (2**attempt), 15.0)

    async def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        last_error: DeepSeekError | None = None
        for attempt in range(self.max_retries):
            try:
                async with self.session.post(
                    url,
                    json=payload,
                    headers=self.json_headers,
                    timeout=self.timeout,
                ) as response:
                    raw_text = await response.text()
                    try:
                        data = json.loads(raw_text) if raw_text else {}
                    except json.JSONDecodeError:
                        data = None

                    if response.status == 200 and isinstance(data, dict):
                        return data

                    message = self._extract_error(data, raw_text)
                    if response.status in {401, 403}:
                        raise DeepSeekAuthError(f"DeepSeek: ошибка авторизации ({response.status}): {message}")
                    if response.status == 402:
                        raise DeepSeekBalanceError(f"DeepSeek: недостаточно средств: {message}")
                    if response.status == 400:
                        raise DeepSeekRequestError(f"DeepSeek отклонил запрос: {message}")
                    if response.status == 429 or response.status in {408, 425, 500, 502, 503, 504}:
                        last_error = DeepSeekRateLimitError(
                            f"DeepSeek временно недоступен (HTTP {response.status}): {message}"
                        )
                        if attempt + 1 < self.max_retries:
                            delay = self._retry_delay(response, attempt)
                            logger.warning(
                                "DeepSeek HTTP %s, повтор %s/%s через %.1f с",
                                response.status,
                                attempt + 1,
                                self.max_retries - 1,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise last_error
                    raise DeepSeekRequestError(
                        f"DeepSeek вернул HTTP {response.status}: {message}"
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = DeepSeekTimeoutError(f"Сетевая ошибка DeepSeek: {exc}")
                if attempt + 1 < self.max_retries:
                    delay = min(1.5 * (2**attempt), 15.0)
                    logger.warning(
                        "Сетевая ошибка DeepSeek (%s), повтор %s/%s через %.1f с",
                        exc,
                        attempt + 1,
                        self.max_retries - 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise last_error from exc

        raise last_error or DeepSeekError("Неизвестная ошибка DeepSeek")

    async def _post_asr(self, path: Path, content_type: str) -> dict[str, Any]:
        data = await asyncio.to_thread(path.read_bytes)
        if len(data) > 8 * 1024 * 1024:
            raise DeepSeekRequestError("Аудиофрагмент больше 8 МБ — ASR его не примет")

        last_error: DeepSeekError | None = None
        for attempt in range(self.max_retries):
            form = aiohttp.FormData()
            form.add_field("file", data, filename=path.name, content_type=content_type)
            try:
                async with self.session.post(
                    self.asr_url,
                    data=form,
                    headers=self.auth_headers,
                    timeout=self.timeout,
                ) as response:
                    raw_text = await response.text()
                    try:
                        payload = json.loads(raw_text) if raw_text else {}
                    except json.JSONDecodeError:
                        payload = None

                    if response.status == 200 and isinstance(payload, dict):
                        return payload

                    message = self._extract_error(payload, raw_text)
                    if response.status in {401, 403}:
                        raise DeepSeekAuthError(f"ASR: ошибка авторизации ({response.status}): {message}")
                    if response.status == 402:
                        raise DeepSeekBalanceError(f"ASR: недостаточно средств: {message}")
                    if response.status == 413:
                        raise DeepSeekRequestError(f"ASR: аудиофрагмент слишком большой: {message}")
                    if response.status == 400:
                        raise DeepSeekRequestError(f"ASR отклонил аудио: {message}")
                    if response.status == 429 or response.status in {408, 500, 502, 503, 504}:
                        last_error = DeepSeekRateLimitError(
                            f"ASR временно недоступен (HTTP {response.status}): {message}"
                        )
                        if attempt + 1 < self.max_retries:
                            delay = self._retry_delay(response, attempt)
                            logger.warning(
                                "ASR HTTP %s, повтор %s/%s через %.1f с",
                                response.status,
                                attempt + 1,
                                self.max_retries - 1,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise last_error
                    raise DeepSeekRequestError(f"ASR вернул HTTP {response.status}: {message}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = DeepSeekTimeoutError(f"Сетевая ошибка ASR: {exc}")
                if attempt + 1 < self.max_retries:
                    delay = min(1.5 * (2**attempt), 15.0)
                    logger.warning(
                        "Сетевая ошибка ASR (%s), повтор %s/%s через %.1f с",
                        exc,
                        attempt + 1,
                        self.max_retries - 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise last_error from exc

        raise last_error or DeepSeekError("Неизвестная ошибка ASR")

    # ------------------------------------------------------------------ API

    async def chat(
        self,
        system_prompt: str,
        user_text: str,
        images: Sequence[ImageAttachment] = (),
    ) -> str:
        if images:
            content: Any = [{"type": "text", "text": user_text}]
            for image in images:
                encoded = base64.b64encode(image.data).decode("ascii")
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{image.mime};base64,{encoded}",
                            "detail": image.detail,
                        },
                    }
                )
        else:
            content = user_text

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": content},
            ],
            "max_tokens": self.max_tokens,
            "stream": False,
            "thinking": {"type": self.thinking},
        }
        if self.thinking == "enabled":
            payload["reasoning_effort"] = self.reasoning_effort
        else:
            payload["temperature"] = self.temperature

        data = await self._post_json(self.chat_url, payload)
        choices = data.get("choices") or []
        if not choices:
            raise DeepSeekRequestError("DeepSeek вернул ответ без choices")

        choice = choices[0]
        message = choice.get("message") or {}
        refusal = message.get("refusal")
        if refusal:
            raise DeepSeekContentBlockedError(f"Модель отказалась отвечать: {refusal}")

        finish_reason = choice.get("finish_reason")
        if finish_reason == "content_filter":
            raise DeepSeekContentBlockedError("Ответ заблокирован фильтром безопасности.")
        if finish_reason == "length":
            logger.warning("Ответ DeepSeek обрезан по max_tokens=%s", self.max_tokens)

        answer = (message.get("content") or "").strip()
        usage = data.get("usage") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        logger.info(
            "DeepSeek: finish=%s prompt=%s completion=%s total=%s cache_hit=%s",
            finish_reason,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            usage.get("total_tokens"),
            prompt_details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens"),
        )
        if not answer:
            raise DeepSeekRequestError("DeepSeek вернул пустой ответ")
        return answer

    async def transcribe_paths(self, paths: Sequence[Path]) -> str:
        parts: list[str] = []
        last_error: DeepSeekError | None = None
        for index, path in enumerate(paths, 1):
            try:
                payload = await self._post_asr(path, _audio_content_type(path))
            except DeepSeekError as exc:
                last_error = exc
                logger.error("ASR: часть %s/%s не распознана: %s", index, len(paths), exc)
                continue
            text = (payload.get("text") or "").strip()
            logger.info(
                "ASR: часть %s/%s, %s символов, duration_ms=%s",
                index,
                len(paths),
                len(text),
                payload.get("duration_ms"),
            )
            if text:
                parts.append(text)
        if not parts and last_error is not None:
            raise last_error
        return "\n\n".join(parts).strip()

    async def transcribe_file(self, path: Path) -> str:
        payload = await self._post_asr(path, _audio_content_type(path))
        return (payload.get("text") or "").strip()
