import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ASSETS = Path(__file__).with_name("assets")


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    openai_key: str = field(repr=False)
    api_base: str = "https://taika-production.up.railway.app"
    db_path: Path = Path("data/taika.db")
    daily_limit: int = 5
    owner_user_id: int | None = None
    pilot_user_ids: frozenset[int] = frozenset()
    asr_model: str = "gpt-transcribe"
    dialogue_model: str = "gpt-6-luna"
    latin_font: str = "Inter-Regular"
    reading_font: str = "Inter-SemiBold"
    thai_font: str = "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf"
    tts_base: str = ""
    tts_token: str = field(default="", repr=False)
    # Reels Maker (owner-only mini app). Off unless REELS_PUBLIC_URL is an https URL.
    reels_url: str | None = None
    web_port: int = 8080

    @classmethod
    def from_env(cls) -> "Config":
        def required(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                raise ValueError(f"{name} is required")
            return value

        token = required("TELEGRAM_BOT_TOKEN")
        key = required("OPENAI_API_KEY")
        try:
            limit = int(os.getenv("TAIKA_DAILY_LIMIT", "5"))
            pilot_ids = frozenset(
                int(value) for value in os.getenv("TAIKA_PILOT_USER_IDS", "").split(",")
                if value.strip()
            )
            if limit < 1 or any(user_id < 1 for user_id in pilot_ids):
                raise ValueError
        except ValueError:
            raise ValueError(
                "TAIKA_DAILY_LIMIT and all TAIKA_PILOT_USER_IDS must be positive integers"
            ) from None
        raw_owner = os.getenv("TAIKA_OWNER_USER_ID", "").strip()
        try:
            owner_id = int(raw_owner) if raw_owner else None
            if owner_id is not None and owner_id < 1:
                raise ValueError
        except ValueError:
            raise ValueError("TAIKA_OWNER_USER_ID must be a positive Telegram user ID") from None

        api_base = os.getenv("TAIKA_API_BASE_URL", cls.api_base).rstrip("/")
        tts_base = os.getenv("TAIKA_TTS_BASE_URL", "").strip().rstrip("/")
        tts_token = os.getenv("TAIKA_STAGING_TOKEN", "").strip()
        if tts_base or tts_token:
            target = urlsplit(tts_base)
            if (not tts_token or target.scheme != "https" or not target.hostname
                    or target.hostname in {urlsplit(api_base).hostname, urlsplit(cls.api_base).hostname}
                    or target.username is not None or target.query or target.fragment or target.path):
                raise ValueError("Set TAIKA_TTS_BASE_URL to a separate HTTPS origin and set TAIKA_STAGING_TOKEN")

        reels_url = os.getenv("REELS_PUBLIC_URL", "").strip().rstrip("/") or None
        if reels_url and not reels_url.startswith("https://"):
            raise ValueError("REELS_PUBLIC_URL must be an https:// URL")
        try:
            web_port = int(os.getenv("PORT", str(cls.web_port)))
        except ValueError:
            raise ValueError("PORT must be an integer") from None

        return cls(
            bot_token=token,
            openai_key=key,
            api_base=api_base,
            db_path=Path(os.getenv("TAIKA_DB_PATH", str(cls.db_path))),
            daily_limit=limit,
            owner_user_id=owner_id,
            pilot_user_ids=pilot_ids,
            asr_model=os.getenv("TAIKA_ASR_MODEL", "").strip() or cls.asr_model,
            dialogue_model=os.getenv("TAIKA_DIALOGUE_MODEL", "").strip() or cls.dialogue_model,
            latin_font=os.getenv("TAIKA_LATIN_FONT", cls.latin_font),
            reading_font=os.getenv("TAIKA_READING_FONT", cls.reading_font),
            thai_font=os.getenv("TAIKA_THAI_FONT", cls.thai_font),
            tts_base=tts_base,
            tts_token=tts_token,
            reels_url=reels_url,
            web_port=web_port,
        )
