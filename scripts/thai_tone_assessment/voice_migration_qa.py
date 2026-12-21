"""Cold before/after quality gate for a pair of disposable Taika API instances."""

import argparse
import csv
import json
import os
import subprocess
import time
import unicodedata
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import requests

from speaker_corpus import check
from spoken_canon import CANON

LESSON = (
    "Куда идёшь?", "Уже ел?", "По счётчику", "Сколько стоит поездка?", "Сколько до аэропорта?",
    "Сколько стоит этот товар?", "Дайте два", "Можно оплатить картой?", "Что посоветуете?", "Не остро",
    "У меня болит здесь", "У меня аллергия", "Где больница?", "Где аптека?", "Кондиционер не работает",
    "Я потерял ключи от дома.", "Как дела?", "Можно воды?", "Наличные?", "Сколько стоит месяц?",
)
AUTHOR = ("где туалет?", "счёт пожалуйста", "говорите медленнее", "будет дождь")
LIVE = (
    ("female", "Сколько будет стоить такси до аэропорта завтра в шесть утра?"),
    ("male", "Моя бронь на имя Анна, но я приеду после полуночи."),
    ("female", "У меня аллергия на арахис. В этом соусе его нет?"),
    ("male", "От Карона до Банг Тао сколько ехать на машине?"),
    ("female", "Без льда и без сиропа, пожалуйста, но с лимоном."),
    ("male", "Уже второй день капает вода с потолка в ванной."),
    ("female", "Можно две бутылки воды по 20 бат и одну без газа?"),
    ("male", "Не закрывайте заказ: за мной зайдут ещё трое."),
)
SIDES = ("before", "after")
ASR_URL = "https://api.openai.com/v1/audio/transcriptions"


def voice_cases(steps_file: Path) -> list[dict]:
    from api import _deterministic_phonetic_from_thai

    steps = {}
    for step in json.loads(steps_file.read_text(encoding="utf-8"))["stepsets"]:
        for item in step["items"]:
            if all(item.get(field) for field in ("ru", "thai", "phonetic")):
                steps.setdefault(item["ru"], item)
    fixtures = []
    for words, catalog, source in ((LESSON, steps, "steps"), (AUTHOR, CANON, "canon")):
        for ru in words:
            thai = catalog[ru]["thai"]
            if ru in ("Куда идёшь?", "Уже ел?"):
                thai += "คะ"
            elif ru == "счёт пожалуйста":
                thai += "ครับ"
            fixtures.append({"ru": ru, "thai": thai, "phonetic": catalog[ru]["phonetic"],
                             "reference": _deterministic_phonetic_from_thai(thai), "source": source})
    return fixtures


def _audio_seconds(path: Path) -> float:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-f", "mp3", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path.resolve())],
        capture_output=True, check=True, text=True, timeout=10,
    )
    return round(float(probe.stdout.strip()), 3)


def _speech(http: requests.Session, base: str, thai: str, out: Path) -> dict:
    start = time.monotonic()
    try:
        response = http.post(f"{base}/tts", json={"text_th": thai, "voice": "nova"}, timeout=20)
    except requests.RequestException as exc:
        return {"error": type(exc).__name__}
    row = {"status": response.status_code, "seconds": round(time.monotonic() - start, 3),
           "cache": response.headers.get("X-TTS-Cache")}
    if response.ok and response.headers.get("Content-Type", "").split(";")[0] == "audio/mpeg" and response.content:
        out.write_bytes(response.content)
        try:
            row["audio_seconds"] = _audio_seconds(out)
        except (OSError, ValueError, subprocess.SubprocessError):
            row["error"] = "invalid MP3"
        else:
            if row["audio_seconds"] > 0:
                row["file"] = out.name
    return row


def _spoken_key(text: str) -> str:
    # Treat spacing and sentence punctuation as formatting, but not Thai tone
    # marks, repetition marks, or separators inside numbers.
    text = unicodedata.normalize("NFC", text).strip().rstrip(".!?…")
    return "".join(ch for ch in text if not ch.isspace())


def _transcribe_mp3(http: requests.Session, path: Path, thai: str, key: str) -> dict:
    try:
        with path.open("rb") as audio:
            response = http.post(
                ASR_URL, headers={"Authorization": f"Bearer {key}"},
                files={"file": (path.name, audio, "audio/mpeg")},
                data={"model": "gpt-transcribe", "languages[]": "th"}, timeout=30,
            )
        response.raise_for_status()
        transcript = response.json().get("text")
        if not isinstance(transcript, str):
            return {"status": "error", "reason": "missing transcript"}
    except (requests.RequestException, ValueError, AttributeError) as exc:
        return {"status": "error", "reason": type(exc).__name__}
    return {"status": "match" if _spoken_key(transcript) == _spoken_key(thai) else "review",
            "text": transcript}


def _translation(http: requests.Session, base: str, ru: str, style: str) -> dict:
    start = time.monotonic()
    try:
        response = http.post(f"{base}/smart_speaker", json={"text_ru": ru, "politeness": style}, timeout=90)
        row = {"status": response.status_code, "seconds": round(time.monotonic() - start, 3)}
        if response.ok:
            row["result"] = response.json()
            row["checks"] = check(ru, style, row["result"])
        return row
    except (requests.RequestException, ValueError) as exc:
        return {"error": type(exc).__name__}


def render_review(report: dict) -> str:
    def text(value) -> str:
        return escape(str(value), quote=True)

    def audio(row: dict) -> str:
        if not row.get("file"):
            return text(row)
        asr = row.get("audio_asr", {})
        return (f'<audio controls preload="none" src="{text(row["file"])}"></audio>'
                f'<br>{text(row["seconds"])} с запрос · {text(row["audio_seconds"])} с аудио'
                f' · cache: {text(row["cache"])}'
                f'<br>Проверка MP3: {text(asr.get("status", "не пройдена"))} {text(asr.get("text", ""))}')

    def translation(row: dict) -> str:
        if not row.get("result"):
            return text(row)
        result = row["result"]
        return (f'{text(result.get("thai", ""))}<br>{text(result.get("phonetic", ""))}'
                f'<br>{text(", ".join(row["checks"]["issues"]) or "no automatic issue")}')

    html = [
        '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Taika · проверка озвучки</title>',
        '<style>body{font:16px system-ui;margin:2rem}th,td{padding:10px;text-align:left;vertical-align:top}'
        'tr:nth-child(even){background:#f8f2f6}audio{max-width:100%}</style>',
        '<h1>Taika · до / после</h1>',
        '<p>Здесь сравнивается один и тот же тайский текст. Проверьте тоны на слух, слова, '
        'частицу, паузы и естественность. Чтение по движку — подсказка для сверки, '
        'не замена проверке на слух. Старый голос и исходное чтение тоже могут ошибаться.</p>',
        '<p lang="th">ฟังเสียงทั้งสองแล้วเทียบกับข้อความภาษาไทย กรุณาให้คะแนน'
        'แต่ละเสียง: ปกติ / ฟังแปลก / ผิด ถ้าผิด โปรดระบุคำที่ออกเสียงผิด '
        'วรรณยุกต์ผิด คำที่หายไปหรือเพิ่มมา หรือจุดที่เว้นจังหวะแปลก</p>',
        ('<p><a href="listening.csv" download>Лист оценок / แบบประเมิน (CSV)</a>. '
        'У нового голоса должно быть 0 ошибок тона и ни одного добавленного или пропущенного слова. '
        'Оценку «странно» нужно разобрать до выпуска. '
        'Расхождение автоматической расшифровки — повод переслушать, а не приговор.</p>')
        if report["speech"] else "",
        '<table><tr><th>Фраза / чтение</th><th>До</th><th>После</th></tr>',
    ]
    for row in report["speech"]:
        html.append(
            f'<tr><td>{text(row["id"])}. {text(row["ru"])}<br>{text(row["thai"])}'
            f'<br>Источник: {text(row["phonetic"])}'
            f'<br>По движку: {text(row["reference"] or "нужна ручная сверка")}</td>'
            f'<td>{audio(row["before"])}</td><td>{audio(row["after"])}</td></tr>'
        )
    html.append('</table><h2>Перевод и чтение</h2><table><tr><th>Русский</th><th>До</th><th>После</th></tr>')
    for row in report["translations"]:
        html.append(
            f'<tr><td>{text(row["ru"])} · {text(row["style"])}'
            f'<br>Изменилось: {text(", ".join(row["changed"]) or "—")}</td>'
            f'<td>{translation(row["before"])}</td><td>{translation(row["after"])}</td></tr>'
        )
    html.append('</table></html>')
    return "\n".join(html)


def run(http: requests.Session, urls: dict[str, str], cases: list[dict], out: Path, phase: str,
        *, asr_key: str = "") -> dict:
    health = {}
    for side in SIDES:
        response = http.get(f"{urls[side]}/health", timeout=10)
        response.raise_for_status()
        meta = response.json()
        health[side] = {key: meta.get(key) for key in ("model", "translate_model", "tts_model")}
    if health["before"] == health["after"]:
        raise ValueError("Both endpoints report the same models; the comparison would not test a migration.")
    out.mkdir(parents=True, exist_ok=False)
    report = {"models": health, "speech": [], "translations": [], "failures": []}
    if phase in ("all", "speech"):
        for index, case in enumerate(cases, 1):
            row = {**case, "id": index}
            for side in SIDES:
                result = row[side] = _speech(http, urls[side], case["thai"], out / f"{index:02}-{side}.mp3")
                if not result.get("file") or result.get("cache") != "miss":
                    report["failures"].append(f"speech {index} {side}: missing audio or not a cold cache miss")
                elif result["seconds"] >= 20:
                    report["failures"].append(f"speech {index} {side}: beyond iOS timeout")
                if result.get("file") and asr_key:
                    asr = result["audio_asr"] = _transcribe_mp3(http, out / result["file"], case["thai"], asr_key)
                    if asr["status"] == "error":
                        report["failures"].append(f"speech {index} {side}: independent ASR unavailable")
            report["speech"].append(row)
    if phase in ("all", "translation"):
        corpus = [("female" if index % 2 == 0 else "male", case["ru"])
                  for index, case in enumerate(cases)] + list(LIVE)
        for style, ru in corpus:
            row = {"ru": ru, "style": style}
            for side in SIDES:
                row[side] = _translation(http, urls[side], ru, style)
                if not row[side].get("result"):
                    report["failures"].append(f"translation {side}: {ru}")
            row["changed"] = [field for field in ("thai", "phonetic", "parts") if
                              row["before"].get("result", {}).get(field) != row["after"].get("result", {}).get(field)]
            report["translations"].append(row)
    if report["speech"]:
        with (out / "listening.csv").open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(("id", "thai", "before (ปกติ / ฟังแปลก / ผิด)",
                             "after (ปกติ / ฟังแปลก / ผิด)", "word / tone / pause notes"))
            writer.writerows((row["id"], row["thai"], "", "", "") for row in report["speech"])
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "review.html").write_text(render_review(report), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=Path, default=Path(__file__).resolve().parents[2] / "steps.json")
    parser.add_argument("--before", required=True, help="Disposable baseline API")
    parser.add_argument("--after", required=True, help="Disposable candidate API")
    parser.add_argument("--phase", choices=("all", "speech", "translation"), default="all")
    parser.add_argument("--out", required=True, type=Path, help="New directory for MP3 files and comparison report")
    parser.add_argument("--live", action="store_true", help="Confirm calls can consume OpenAI credits")
    args = parser.parse_args()
    urls = {"before": args.before.rstrip("/"), "after": args.after.rstrip("/")}
    for url in urls.values():
        if urlsplit(url).hostname == "taika-production.up.railway.app":
            parser.error("Use an isolated API, not taika-production.")
    if len(set(urls.values())) != 2 or not args.live:
        parser.error("Supply two different test endpoints, and pass --live to run billable API calls.")
    asr_key = os.getenv("OPENAI_API_KEY", "").strip()
    if args.phase != "translation" and not asr_key:
        parser.error("Set OPENAI_API_KEY for the independent transcription of generated MP3s.")
    with requests.Session() as http:
        report = run(http, urls, voice_cases(args.steps), args.out, args.phase, asr_key=asr_key)
    discrepancies = sum(row[side].get("audio_asr", {}).get("status") == "review"
                        for row in report["speech"] for side in SIDES)
    print(f"{args.out / 'review.html'} · {len(report['failures'])} automatic failures; "
          f"{discrepancies} transcript discrepancies; human review required")
    return bool(report["failures"])


if __name__ == "__main__":
    raise SystemExit(main())
