import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    openai_key: str = field(repr=False)
    api_base: str = "https://taika-production.up.railway.app"
    db_path: Path = Path("data/taika.db")
    daily_limit: int = 5
    pilot_user_ids: frozenset[int] = frozenset()
    asr_model: str = "gpt-4o-mini-transcribe"
    latin_font: str = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    thai_font: str = "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf"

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

        return cls(
            bot_token=token,
            openai_key=key,
            api_base=os.getenv("TAIKA_API_BASE_URL", cls.api_base).rstrip("/"),
            db_path=Path(os.getenv("TAIKA_DB_PATH", str(cls.db_path))),
            daily_limit=limit,
            pilot_user_ids=pilot_ids,
            asr_model=os.getenv("TAIKA_ASR_MODEL", cls.asr_model),
            latin_font=os.getenv("TAIKA_LATIN_FONT", cls.latin_font),
            thai_font=os.getenv("TAIKA_THAI_FONT", cls.thai_font),
        )
