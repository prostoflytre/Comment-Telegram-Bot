"""Точка входа Telegram-бота."""

from __future__ import annotations

import asyncio
import logging
import sys

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.types import BotCommand

from config import ConfigError, load_settings
from deepseek import DeepSeekClient
from handlers import BotContext, SystemPrompt, build_router
from media import FFmpeg

logger = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="start", description="Запуск и краткая справка"),
    BotCommand(command="help", description="Подробная справка"),
    BotCommand(command="id", description="ID чата и пользователя"),
    BotCommand(command="ping", description="Проверить, что бот работает"),
]


async def _get_me_with_retry(bot: Bot, retry_delay: float = 5.0):
    """Ждёт доступности Telegram API, например пока поднимается VPN/прокси."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return await bot.get_me()
        except TelegramNetworkError as exc:
            logger.warning(
                "Telegram недоступен (попытка %s): %s. Повтор через %.0f с. "
                "Проверьте VPN/прокси и доступ к api.telegram.org.",
                attempt,
                exc,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)


async def run() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    prompt = SystemPrompt(settings.system_prompt_file)
    ffmpeg = FFmpeg(settings)
    if ffmpeg.available:
        logger.info("ffmpeg готов: %s", ffmpeg.describe())
    else:
        logger.warning(
            "ffmpeg/ffprobe не найдены (%s). Аудио и видео не будут обрабатываться; "
            "голосовые и короткие Ogg/WAV могут распознаваться напрямую. "
            "Установите ffmpeg и перезапустите бота.",
            ffmpeg.describe(),
        )

    async with aiohttp.ClientSession() as session:
        bot = Bot(
            token=settings.telegram_bot_token,
            default=DefaultBotProperties(parse_mode=None),
        )
        try:
            try:
                me = await _get_me_with_retry(bot)
            except TelegramUnauthorizedError as exc:
                logger.error("Неверный токен Telegram-бота: %s", exc)
                raise SystemExit(1) from exc
            except TelegramAPIError as exc:
                logger.error("Не удалось подключиться к Telegram: %s", exc)
                raise SystemExit(1) from exc

            ctx = BotContext(
                bot=bot,
                settings=settings,
                deepseek=DeepSeekClient(session, settings),
                ffmpeg=ffmpeg,
                prompt=prompt,
                semaphore=asyncio.Semaphore(settings.max_concurrent),
                bot_id=me.id,
                bot_username=me.username or "",
            )
            logger.info(
                "Бот @%s (ID %s) запущен, модель %s",
                me.username,
                me.id,
                settings.deepseek_model,
            )
            if me.can_read_all_group_messages:
                logger.info("Privacy mode отключён: бот видит все сообщения в группах")
            else:
                logger.warning(
                    "Privacy mode включён: бот видит только команды, упоминания и ответы. "
                    "Если бот не администратор группы, посты канала могут не доходить. "
                    "Отключите Group Privacy в BotFather или сделайте бота админом."
                )
            logger.info(
                "Настройки: trigger_mode=%s, owner_ids=%s, "
                "allowed_chat_types=%s, allowed_chat_ids=%s",
                settings.trigger_mode,
                ",".join(str(owner_id) for owner_id in sorted(settings.owner_ids)),
                ",".join(sorted(settings.allowed_chat_types)),
                ",".join(str(chat_id) for chat_id in sorted(settings.allowed_chat_ids)) or "все",
            )

            dispatcher = Dispatcher()
            dispatcher.include_router(build_router(ctx))

            try:
                await bot.set_my_commands(COMMANDS)
            except TelegramAPIError as exc:
                logger.warning("Не удалось установить команды бота: %s", exc)

            # Снимаем вебхук, если он был установлен ранее, но НЕ сбрасываем
            # накопившиеся обновления: после старта будут обработаны
            # my_chat_member о добавлении в группы, пока бот был выключен,
            # и бот выйдет из неразрешённых групп.
            try:
                await bot.delete_webhook(drop_pending_updates=False)
            except TelegramAPIError as exc:
                logger.warning("Не удалось снять вебхук: %s", exc)

            await dispatcher.start_polling(
                bot,
                allowed_updates=dispatcher.resolve_used_update_types(),
            )
        finally:
            await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
