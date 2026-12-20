import re
from ctypes import CDLL, POINTER, c_char_p, c_int, c_size_t
from ctypes.util import find_library
from functools import lru_cache
from html import escape
from threading import Lock

from .api import Phrase

ARROWS = "→↓↘↑↗"
TONES = dict(zip(("Mid", "Low", "Falling", "High", "Rising"), ARROWS))
NO_TONE = "Не удалось расслышать тон. Запиши фразу ещё раз в тихом месте, не торопясь."
THAI_RUN = re.compile(r"[\u0e01-\u0e3a\u0e40-\u0e4e]+")
SENTENCE_END = re.compile(r"[.!?…]+[»”\")]*\s+| *\n+ *")
ABBREVIATION = re.compile(r"(?:\b[а-яa-z]|\b(?:ул|г-н|д|кв|стр|корп|им|напр|руб))\.$", re.I)
MAX_STEPS = 4
THAI_BREAK_LOCK = Lock()


def request_steps(text: str) -> tuple[str, ...]:
    """Split at explicit pauses, without guessing where a Russian clause ends."""
    steps = []
    start = 0
    for boundary in SENTENCE_END.finditer(text):
        if len(steps) == MAX_STEPS - 1:
            break
        prefix = text[start:boundary.end()].strip()
        if ABBREVIATION.search(prefix) or not any(ch.isalnum() for ch in prefix):
            continue
        if any(ch.isalnum() for ch in text[boundary.end():]):
            steps.append(" ".join(prefix.split()))
            start = boundary.end()
    steps.append(" ".join(text[start:].split()))
    return tuple(steps)


@lru_cache(maxsize=1)
def _thai_breaker():
    name = find_library("thai")
    if not name:
        return None
    lib = CDLL(name)
    breaker = lib.th_brk
    breaker.argtypes = (c_char_p, POINTER(c_int), c_size_t)
    breaker.restype = c_int
    return breaker


@lru_cache(maxsize=128)
def spaced_thai(text: str) -> str:
    """Dictionary breaks are for display only. Keep the original Thai for TTS and copying."""
    breaker = _thai_breaker()
    if breaker is None:
        return text

    def split(match: re.Match) -> str:
        run = match.group()
        if len(run) < 2:
            return run
        positions = (c_int * len(run))()
        with THAI_BREAK_LOCK:
            count = breaker(run.encode("tis-620"), positions, len(positions))
        ends = sorted({pos for pos in positions[:max(count, 0)] if 0 < pos < len(run)})
        return " ".join(run[start:end] for start, end in zip([0, *ends], [*ends, len(run)]))

    return THAI_RUN.sub(split, text)


def reading(phrase: Phrase) -> str:
    def key(text: str) -> str:
        return "".join(ch for ch in text.casefold() if ch.isalpha() or ch in ARROWS)

    if phrase.parts and key("".join(p.reading for p in phrase.parts)) == key(phrase.phonetic):
        return " · ".join(p.reading.strip() for p in phrase.parts)

    # Do not replace the canonical reading with a partial glossary.
    # A hyphen after an arrow is a syllable boundary *within* a word.
    text = re.sub(rf"([{ARROWS}])(?=[а-яё])", r"\1 ", phrase.phonetic, flags=re.I)
    return " · ".join(text.split())


def phrase_caption(steps: tuple[Phrase, ...], *, pretty: bool = True) -> str:
    blocks = []
    for index, phrase in enumerate(steps, 1):
        title = f"<b>{index}.</b> {escape(phrase.ru)}" if len(steps) > 1 else escape(phrase.ru)
        pronunciation = reading(phrase) if pretty else phrase.phonetic
        thai = spaced_thai(phrase.thai) if pretty else phrase.thai
        blocks.append(f"{title}\n<b>{escape(pronunciation)}</b>\n{escape(thai)}")
    return "\n\n".join(blocks)


def tone_feedback(data: dict) -> list[str]:
    syllables = data.get("syllables")
    if not isinstance(syllables, list):
        return [NO_TONE]
    rows = []
    matches = retries = unheard = 0
    for index, syllable in enumerate(syllables, 1):
        if not isinstance(syllable, dict):
            continue
        label = syllable.get("syllable")
        # Use the recognisable Cyrillic label sent by /assess, not a row number when it exists.
        label = "".join(re.findall(r"[а-яё‑-]", label.lower())) if isinstance(label, str) else ""
        label = escape(label.strip("-‑")[:36]) or f"Слог {index}"
        expected = syllable.get("tone_expected")
        actual = syllable.get("tone_actual")
        want = TONES.get(expected, "") if isinstance(expected, str) else ""
        got = TONES.get(actual, "") if isinstance(actual, str) else ""
        if not want or not got:
            unheard += 1
            row = f"— <b>{label}{want}</b> · не расслышала"
        elif want == got:
            matches += 1
            row = f"✓ <b>{label}{want}</b> · похоже"
        else:
            retries += 1
            row = f"↻ <b>{label}{want}</b> · эталон {want}, услышала {got}"
        rows.append(row)
    if not matches and not retries:
        return [NO_TONE]
    summary = f"<b>Сравним с эталоном</b>\n✓ Похоже: {matches}  ·  ↻ Повтори: {retries}"
    if unheard:
        summary += f"  ·  — Не слышно: {unheard}"
    messages = [summary]
    for row in rows:
        if len(messages[-1]) + len(row) + 2 > 3500:
            messages.append(row)
        else:
            messages[-1] += f"\n{row}"
    messages[-1] += "\n\n<i>Это подсказка по тонам. Сначала послушай эталон.</i>"
    return messages
