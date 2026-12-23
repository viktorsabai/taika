"""Reels Maker: owner-only Telegram mini app served next to the polling bot.

The page itself is public static HTML; every API call must carry Telegram's signed
initData and is accepted only for the configured owner (checked here, on the server).
No video or phrase content is logged.
"""
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from telegram import Bot, InputFile
from telegram.error import TelegramError

from .api import Phrase, ServiceError, Services
from .config import Config
from .presentation import display_russian, reading
from .store import Store

LOG = logging.getLogger(__name__)
PAGE = Path(__file__).with_name("web") / "reels.html"
INIT_DATA_MAX_AGE = 24 * 60 * 60
MAX_VIDEO_BYTES = 50 * 1024 * 1024  # Bot API upload limit
RUSSIAN_LIMIT = 120
VIDEO_TYPES = {"video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}


def verify_init_data(init_data: str, bot_token: str, *, now: float | None = None) -> dict | None:
    """Return the Telegram user object if initData is genuinely signed and fresh, else None."""
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = fields.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        age = (now if now is not None else time.time()) - int(fields["auth_date"])
        user = json.loads(fields["user"])
    except (KeyError, ValueError):
        return None
    if age > INIT_DATA_MAX_AGE or age < -60 or not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return user


def phrase_json(phrase_id: str, phrase: Phrase, source: str = "") -> dict:
    return {
        "id": phrase_id, "ru": display_russian(phrase.ru), "thai": phrase.thai,
        "reading": reading(phrase), "source": source,
    }


class ReelsApp:
    def __init__(self, config: Config, services: Services, store: Store, bot: Bot):
        self.config = config
        self.services = services
        self.store = store
        self.bot = bot

    def owner(self, request: web.Request) -> int:
        user = verify_init_data(request.headers.get("X-Init-Data", ""), self.config.bot_token)
        if user is None or self.config.owner_user_id is None or user["id"] != self.config.owner_user_id:
            raise web.HTTPForbidden(text="owner only")
        return user["id"]

    async def page(self, _request: web.Request) -> web.Response:
        return web.Response(
            body=PAGE.read_bytes(), content_type="text/html", charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def phrases(self, request: web.Request) -> web.Response:
        user_id = self.owner(request)
        return web.json_response({
            "phrases": [phrase_json(*item) for item in self.store.reels_phrases(user_id)],
        })

    async def add_phrase(self, request: web.Request) -> web.Response:
        user_id = self.owner(request)
        try:
            ru = " ".join(str((await request.json()).get("ru", "")).split())
        except ValueError:
            raise web.HTTPBadRequest(text="bad json") from None
        if not any(ch.isalnum() for ch in ru) or len(ru) > RUSSIAN_LIMIT:
            raise web.HTTPBadRequest(text="phrase")
        try:
            phrase = await self.services.translate(ru, self.store.politeness(user_id))
        except ServiceError:
            raise web.HTTPBadGateway(text="translate") from None
        phrase_id = self.store.reels_remember(user_id, phrase, "reels")
        return web.json_response(phrase_json(phrase_id, phrase, "reels"))

    async def forget_phrase(self, request: web.Request) -> web.Response:
        self.store.reels_forget(self.owner(request), request.match_info["phrase_id"])
        return web.json_response({"ok": True})

    async def speak(self, request: web.Request) -> web.Response:
        user_id = self.owner(request)
        phrase_id = request.match_info["phrase_id"]
        known = {pid: phrase for pid, phrase, _ in self.store.reels_phrases(user_id, limit=500)}
        if phrase_id not in known:
            raise web.HTTPNotFound()
        try:
            audio = await self.services.speak(known[phrase_id].thai)
        except ServiceError:
            raise web.HTTPBadGateway(text="tts") from None
        return web.Response(body=audio, content_type="audio/mpeg", headers={"Cache-Control": "private, max-age=86400"})

    async def send_take(self, request: web.Request) -> web.Response:
        user_id = self.owner(request)
        content_type = request.content_type.split(";")[0]
        extension = VIDEO_TYPES.get(content_type)
        if extension is None:
            raise web.HTTPUnsupportedMediaType()
        data = await request.read()
        if not data or len(data) > MAX_VIDEO_BYTES:
            raise web.HTTPRequestEntityTooLarge(MAX_VIDEO_BYTES, len(data))
        name = f"take.{extension}"
        try:
            if extension == "mp4":
                await self.bot.send_video(
                    user_id, InputFile(data, filename=name), supports_streaming=True, read_timeout=120, write_timeout=120,
                )
            else:
                await self.bot.send_document(
                    user_id, InputFile(data, filename=name), read_timeout=120, write_timeout=120,
                )
        except TelegramError as exc:
            LOG.warning("take upload failed (%s)", type(exc).__name__)
            raise web.HTTPBadGateway(text="telegram") from None
        return web.json_response({"ok": True})


async def health(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


def build_app(reels: ReelsApp) -> web.Application:
    app = web.Application(client_max_size=MAX_VIDEO_BYTES + 1024 * 1024)
    app.add_routes([
        web.get("/healthz", health),
        web.get("/reels", reels.page),
        web.get("/reels/api/phrases", reels.phrases),
        web.post("/reels/api/phrases", reels.add_phrase),
        web.delete("/reels/api/phrases/{phrase_id}", reels.forget_phrase),
        web.get("/reels/api/speak/{phrase_id}", reels.speak),
        web.post("/reels/api/take", reels.send_take),
    ])
    return app


async def start_server(reels: ReelsApp) -> web.AppRunner:
    runner = web.AppRunner(build_app(reels), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", reels.config.web_port).start()
    LOG.info("Reels Maker is listening on port %s", reels.config.web_port)
    return runner
