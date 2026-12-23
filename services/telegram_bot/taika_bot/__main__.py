import logging

import httpx
from telegram.error import InvalidToken
from telegram.ext import Application

from .api import Services
from .audio import slow_speech
from .bot import TaikaBot, register, setup_commands
from .card import check_fonts
from .reels import ReelsApp, start_server
from .config import Config
from .store import Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Request URLs can contain the Telegram token and must not go into logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        config = Config.from_env()
        check_fonts(config.latin_font, config.thai_font, config.reading_font)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    client = httpx.AsyncClient(timeout=httpx.Timeout(90, connect=10))
    store = Store(config.db_path)

    web_runner = None

    async def start_web(application: Application) -> None:
        nonlocal web_runner
        await setup_commands(application)
        if config.reels_url and config.owner_user_id:
            web_runner = await start_server(ReelsApp(config, services, store, application.bot))

    async def close_client(_application: Application) -> None:
        if web_runner is not None:
            await web_runner.cleanup()
        await client.aclose()

    services = Services(
        client, config.api_base, config.openai_key, config.asr_model,
        dialogue_model=config.dialogue_model, prepare_audio=slow_speech,
        tts_base=config.tts_base, tts_token=config.tts_token,
    )
    try:
        application = (
            Application.builder()
            .token(config.bot_token)
            .concurrent_updates(12)
            .read_timeout(20)
            .write_timeout(20)
            .media_write_timeout(30)
            .post_init(start_web)
            .post_shutdown(close_client)
            .build()
        )
        register(application, TaikaBot(config, services, store))
        application.run_polling(allowed_updates=["message", "callback_query"])
    except InvalidToken:
        raise SystemExit("TELEGRAM_BOT_TOKEN was rejected by Telegram") from None
    finally:
        store.close()


if __name__ == "__main__":
    main()
