"""Compare the old and new transcriber on the same real Telegram recordings."""

import argparse
import asyncio
import json
import os
import subprocess
import unicodedata
from pathlib import Path

import httpx

from .api import Phrase, ServiceError, Services
from .bot import RUSSIAN_LIMIT, VOICE_BYTES, VOICE_SECONDS
from .config import Config
from .dialogue import expects_name, has_thai, looks_like_name, recognition_prompt


def _normalized(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFC", text).casefold()
                   if not ch.isspace() and not unicodedata.category(ch).startswith("P"))


def _load_cases(manifest: Path) -> list:
    items = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        raise ValueError("Provide 1 to 30 recordings.")
    cases = []
    for item in items:
        path = manifest.parent / item["file"]
        refs = item["accepted"]
        if (item["language"] not in ("th", "ru") or not isinstance(refs, list)
                or not refs or not all(isinstance(s, str) and _normalized(s) for s in refs)):
            raise ValueError("Each recording needs a language and at least one approved transcript.")
        if path.stat().st_size > VOICE_BYTES:
            raise ValueError(f"{path.name}: recording exceeds the Telegram bot size limit.")
        data = path.read_bytes()
        if not data.startswith(b"OggS"):
            raise ValueError(f"{path.name}: expected a Telegram Ogg voice note.")
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path.resolve())],
            check=True, timeout=10, capture_output=True, text=True,
        )
        if not 0 < float(result.stdout.strip()) <= VOICE_SECONDS:
            raise ValueError(f"{path.name}: recording must be up to 30 seconds.")
        cases.append((item, data))
    return cases


async def compare(client: httpx.AsyncClient, api_key: str, cases: list) -> dict:
    models = ("gpt-4o-mini-transcribe", Config.asr_model)
    rows = []
    for item, audio in cases:
        question = Phrase(item.get("question_ru", ""), item.get("question", ""), "")
        thai = item["language"] == "th"
        prompt = recognition_prompt(question) if thai and question.thai else None
        refs = {_normalized(s) for s in item["accepted"]}
        row = {"file": item["file"], "language": item["language"], "accepted": item["accepted"], "results": {}}
        for model in models:
            services = Services(client, Config.api_base, api_key, model, dialogue_model=Config.dialogue_model)
            try:
                heard = " ".join((await services.transcribe(audio, language=item["language"], prompt=prompt)).split())
            except ServiceError:
                row["results"][model] = {"error": "transcribe"}
                continue
            matches = _normalized(heard) in refs
            can_continue = len(heard) <= RUSSIAN_LIMIT and (
                has_thai(heard) or (expects_name(question) and looks_like_name(heard))
                if thai else any(ch.isalnum() for ch in heard)
            )
            row["results"][model] = {
                "heard": heard, "empty": not heard, "matches_reference": matches, "can_continue": can_continue,
                "routed_needs_review": can_continue and not matches,
            }
        rows.append(row)
    return {
        "counts": {
            model: {
                key: sum(bool(row["results"][model].get(key)) for row in rows)
                for key in ("error", "empty", "matches_reference", "can_continue", "routed_needs_review")
            }
            for model in models
        },
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="Local JSON; may include private speech transcripts")
    parser.add_argument("--live", action="store_true", help="Confirm sending these recordings to OpenAI")
    args = parser.parse_args()
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not args.live or not key or args.out.exists():
        parser.error("Provide OPENAI_API_KEY in the environment, a new output file, and --live.")
    cases = _load_cases(args.manifest)

    async def run() -> dict:
        async with httpx.AsyncClient(timeout=45) as client:
            return await compare(client, key, cases)

    with args.out.open("x", encoding="utf-8") as file:
        result = asyncio.run(run())
        json.dump(result, file, ensure_ascii=False, indent=2)
    print(json.dumps(result["counts"], ensure_ascii=False))
    return any(count["error"] for count in result["counts"].values())


if __name__ == "__main__":
    raise SystemExit(main())
