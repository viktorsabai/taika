import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

LOG = logging.getLogger(__name__)
ASR_URL = "https://api.openai.com/v1/audio/transcriptions"


class ServiceError(Exception):
    def __init__(self, step: str):
        super().__init__(step)
        self.step = step


@dataclass(frozen=True)
class Part:
    reading: str
    meaning: str


@dataclass(frozen=True)
class Phrase:
    ru: str
    thai: str
    phonetic: str
    parts: tuple[Part, ...] = ()


def parse_parts(raw: object) -> tuple[Part, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        Part(item["p"], item["m"])
        for item in raw
        if isinstance(item, dict)
        and all(isinstance(item.get(key), str) and item[key].strip() for key in ("p", "m"))
    )


class Services:
    def __init__(
        self, client: httpx.AsyncClient, api_base: str, openai_key: str, asr_model: str,
        *, prepare_audio: Callable[[bytes], Awaitable[bytes]] | None = None,
    ):
        self.client = client
        self.api_base = api_base
        self.openai_key = openai_key
        self.asr_model = asr_model
        self.prepare_audio = prepare_audio

    async def _post(self, step: str, url: str, *, audio: bool = False, **kwargs):
        try:
            response = await self.client.post(url, **kwargs)
            response.raise_for_status()
            payload = response.content if audio else response.json()
            if audio and (not payload or response.headers.get("content-type", "").split(";")[0] != "audio/mpeg"):
                raise ValueError("expected MP3")
            if not audio and not isinstance(payload, dict):
                raise ValueError("expected JSON object")
            return payload
        except httpx.HTTPStatusError as exc:
            LOG.warning("%s failed (HTTP %s)", step, exc.response.status_code)
        except (httpx.RequestError, ValueError) as exc:
            LOG.warning("%s failed (%s)", step, type(exc).__name__)
        raise ServiceError(step)

    async def translate(self, ru: str, politeness: str) -> Phrase:
        data = await self._post(
            "translate", f"{self.api_base}/smart_speaker", json={"text_ru": ru, "politeness": politeness}
        )
        thai, phonetic = data.get("thai"), data.get("phonetic")
        if not all(isinstance(value, str) and value.strip() for value in (thai, phonetic)):
            raise ServiceError("translate")
        return Phrase(ru, thai, phonetic, parse_parts(data.get("parts")))

    async def words(self, phrase: Phrase) -> tuple[Part, ...]:
        data = await self._post(
            "words", f"{self.api_base}/phrase_parts",
            json={"text_ru": phrase.ru, "text_th": phrase.thai, "phonetic": phrase.phonetic},
        )
        return parse_parts(data.get("parts"))

    async def speak(self, thai: str) -> bytes:
        audio = await self._post("tts", f"{self.api_base}/tts", audio=True, json={"text_th": thai})
        return await self.prepare_audio(audio) if self.prepare_audio else audio

    async def transcribe(self, ogg: bytes) -> str:
        data = await self._post(
            "transcribe", ASR_URL,
            headers={"Authorization": f"Bearer {self.openai_key}"},
            data={"language": "ru", "model": self.asr_model},
            files={"file": ("request.ogg", ogg, "audio/ogg")},
        )
        text = data.get("text")
        if not isinstance(text, str):
            raise ServiceError("transcribe")
        return text

    async def assess(self, phrase: Phrase, ogg: bytes) -> dict:
        return await self._post(
            "assess", f"{self.api_base}/assess",
            data={"text": phrase.thai, "phonetic": phrase.phonetic},
            files={"file": ("practice.ogg", ogg, "audio/ogg")},
        )
