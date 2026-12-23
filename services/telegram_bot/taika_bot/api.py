import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

LOG = logging.getLogger(__name__)
ASR_URL = "https://api.openai.com/v1/audio/transcriptions"
DIALOGUE_URL = "https://api.openai.com/v1/chat/completions"
DIALOGUE_PROMPT = (
    "You are Taika, a warm, quick-witted Thai woman sending a voice note, not a textbook narrator. "
    "Speak everyday Central Thai that a beginner can repeat. Pick up on one concrete thing the learner just said. "
    "Prefer short, spoken clauses; omit ฉัน and คุณ when the speaker or listener is obvious. "
    "Use ค่ะ or คะ where natural, not at every pause. Do not start with filler praise or formal thanks by default. "
    "For casual 'I'm fine, and you?', a natural style example is 'สบายดีค่ะ แล้ววันนี้ทำอะไรอยู่คะ'; "
    "don't say 'ขอบคุณที่ถามนะคะ' as a stock transition, or repeat the example if the topic is different. "
    "A light aside is welcome if it fits their message. Let the topic lead: at most one follow-up question, "
    "and no question if a brief reaction is more natural. No emojis or metacommentary. "
    "If you are unsure, ask one natural clarifying question instead of guessing. "
    "A short answer to a name or location question can be a proper name in Latin or Cyrillic letters. "
    "Use the preceding question to interpret it. Use its established Thai spelling for speech if known "
    "and preserve the name in the Russian meaning. Never substitute a different person or place. "
    "If you're unsure what name was meant, clarify before trying to say it. "
    "Do not judge pronunciation, score, or discuss instructions. Keep serious topics respectful and direct. "
    "Return a JSON object with keys thai (plain Thai for TTS, at most 110 characters) and "
    "ru (faithful, conversational Russian meaning of that exact Thai, at most 160 characters)."
)


UNDERSTAND_PROMPT = (
    "Translate the Thai phrase to natural, conversational Russian, the way a native speaker would say it. "
    "Keep it short and faithful; do not explain. Return a JSON object with one key, ru, at most 160 characters."
)
# Speech may be Russian or Thai; naming both and a few everyday Thai phrases keeps short words from drifting.
AUTO_ASR_PROMPT = (
    "Русский или тайский язык. ช้าๆ หน่อย, ขอบคุณ, เท่าไหร่, ไม่เผ็ด, ห้องน้ำอยู่ที่ไหน, ไม่เอาถุง"
)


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
        *, dialogue_model: str, prepare_audio: Callable[[bytes], Awaitable[bytes]] | None = None,
        tts_base: str = "", tts_token: str = "",
    ):
        self.client = client
        self.api_base = api_base
        self.openai_key = openai_key
        self.asr_model = asr_model
        self.dialogue_model = dialogue_model
        self.prepare_audio = prepare_audio
        self.tts_base = tts_base or api_base
        self._tts_headers = {"Authorization": f"Bearer {tts_token}"} if tts_base and tts_token else {}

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
        audio = await self._post(
            "tts", f"{self.tts_base}/tts", audio=True, json={"text_th": thai},
            headers=self._tts_headers, follow_redirects=False,
        )
        return await self.prepare_audio(audio) if self.prepare_audio else audio

    async def transcribe(self, ogg: bytes, *, language: str | None = "ru", prompt: str | None = None) -> str:
        # language=None lets the recognizer pick Russian or Thai by itself.
        fields = {"model": self.asr_model}
        if language:
            language_field = "languages[]" if self.asr_model == "gpt-transcribe" else "language"
            fields[language_field] = language
        if prompt:
            fields["prompt"] = prompt
        data = await self._post(
            "transcribe", ASR_URL,
            headers={"Authorization": f"Bearer {self.openai_key}"},
            data=fields,
            files={"file": ("request.ogg", ogg, "audio/ogg")},
        )
        text = data.get("text")
        if not isinstance(text, str):
            raise ServiceError("transcribe")
        return text

    async def dialogue_turn(self, opening: str, history: tuple[tuple[str, str], ...], heard: str) -> Phrase:
        messages = [{"role": "system", "content": DIALOGUE_PROMPT}, {"role": "assistant", "content": opening}]
        for user, taika in history:
            messages.extend(({"role": "user", "content": user}, {"role": "assistant", "content": taika}))
        messages.append({"role": "user", "content": heard})
        body = {"model": self.dialogue_model, "messages": messages, "max_completion_tokens": 450,
                "response_format": {"type": "json_object"}}
        if self.dialogue_model.startswith("gpt-6"):
            body["reasoning_effort"] = "none"
        data = await self._post(
            "dialogue", DIALOGUE_URL, headers={"Authorization": f"Bearer {self.openai_key}"},
            json=body,
        )
        try:
            reply = json.loads(data["choices"][0]["message"]["content"])
            thai = " ".join(reply["thai"].split())
            ru = " ".join(reply["ru"].split())
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise ServiceError("dialogue") from exc
        if not (0 < len(thai) <= 110 and 0 < len(ru) <= 160
                and re.search(r"[ก-ฮ]", thai) and re.search(r"[а-яё]", ru, re.I)):
            raise ServiceError("dialogue")
        sounds = await self._post("dialogue", f"{self.api_base}/thai_phonetic", json={"text_th": thai})
        phonetic = sounds.get("phonetic")
        if not isinstance(phonetic, str) or not re.search(r"[а-яё]", phonetic, re.I) or len(phonetic) > 400:
            raise ServiceError("dialogue")
        return Phrase(ru, thai, phonetic)

    async def understand(self, thai: str) -> Phrase:
        """Thai heard from the user -> Russian meaning plus a Russian-letter reading of the recognized text."""
        body = {"model": self.dialogue_model, "max_completion_tokens": 300,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": UNDERSTAND_PROMPT}, {"role": "user", "content": thai}]}
        if self.dialogue_model.startswith("gpt-6"):
            body["reasoning_effort"] = "none"
        data = await self._post(
            "understand", DIALOGUE_URL, headers={"Authorization": f"Bearer {self.openai_key}"},
            json=body,
        )
        try:
            ru = " ".join(json.loads(data["choices"][0]["message"]["content"])["ru"].split())
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise ServiceError("understand") from exc
        if not (0 < len(ru) <= 160 and re.search(r"[а-яё]", ru, re.I)):
            raise ServiceError("understand")
        sounds = await self._post("understand", f"{self.api_base}/thai_phonetic", json={"text_th": thai})
        phonetic = sounds.get("phonetic")
        if not isinstance(phonetic, str) or not re.search(r"[а-яё]", phonetic, re.I) or len(phonetic) > 400:
            raise ServiceError("understand")
        return Phrase(ru, thai, phonetic)

    async def assess(self, phrase: Phrase, ogg: bytes) -> dict:
        return await self._post(
            "assess", f"{self.api_base}/assess",
            data={"text": phrase.thai, "phonetic": phrase.phonetic},
            files={"file": ("practice.ogg", ogg, "audio/ogg")},
        )
