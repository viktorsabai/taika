import re
from ctypes import CDLL, POINTER, c_char_p, c_int, c_size_t
from ctypes.util import find_library
from functools import lru_cache
from html import escape
from threading import Lock

from .api import Part, Phrase

ARROWS = "→↓↘↑↗"
TONES = dict(zip(("Mid", "Low", "Falling", "High", "Rising"), ARROWS))
TONE_NAMES = dict(zip(ARROWS, ("ровный", "низкий", "падающий", "высокий", "восходящий")))
NO_TONE = "Тон я не расслышала. Ну-ка ещё раз: чуть ближе к микрофону и без спешки."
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


def display_pronunciation(raw: str, *, thai: str = "") -> str:
    """Keep the server's word spaces and mark syllables within a word with a middle dot."""
    text = raw.replace("\ufe0e", "").replace("\ufe0f", "")
    text = re.sub(rf"\s+([{ARROWS}])", r"\1", text)
    text = re.sub(r"(?<=\S)[-‐‑‒–—−·]+(?=\S)", "·", text)
    text = re.sub(rf"([{ARROWS}])(?=[а-яё])", r"\1·", text, flags=re.I)
    text = " ".join(token for token in text.split() if not re.fullmatch(r"[-‐‑‒–—−·]+", token))
    # Older authored/cached lines sometimes encode colloquial ยังไง as two words.
    # Only repair the matching reading when that Thai word is present.
    if "ยังไง" in thai:
        text = re.sub(rf"\b(янг[{ARROWS}]?) (нгай[{ARROWS}]?)(?= |$)", r"\1·\2", text, flags=re.I)
    return text


def reading(phrase: Phrase) -> str:
    return display_pronunciation(phrase.phonetic, thai=phrase.thai)


def display_russian(raw: str) -> str:
    """Tidy surface punctuation, without rewriting the text sent to the translator."""
    text = " ".join(raw.split())
    text = re.sub(r"\s+([,.!?…;:])", r"\1", text)
    # A frequent unpunctuated greeting from ASR; do not infer commas in free text.
    text = re.sub(r"^(привет) (как дела\b)", r"\1, \2", text, flags=re.I)
    return re.sub(r'^(["«„“(]*)([а-яё])', lambda m: m[1] + m[2].upper(), text)


def phrase_caption(steps: tuple[Phrase, ...], *, pretty: bool = True) -> str:
    blocks = []
    for index, phrase in enumerate(steps, 1):
        title = escape(display_russian(phrase.ru))
        if len(steps) > 1:
            title = f"<b>{index}.</b> {title}"
        pronunciation = reading(phrase)
        thai = spaced_thai(phrase.thai) if pretty else phrase.thai
        gap = "\n\n" if pretty else "\n"
        blocks.append(f"{title}{gap}<b>{escape(pronunciation)}</b>\n{escape(thai)}")
    return "\n\n".join(blocks)


def word_breakdown(sections: list[tuple[Phrase, tuple[Part, ...] | None]]) -> list[str]:
    header = "🔎 <b>По словам</b>"
    messages = [header]

    def compact(text: str, limit: int) -> str:
        text = " ".join(text.split())
        return escape(text[:limit - 1] + "…" if len(text) > limit else text)

    for index, (phrase, parts) in enumerate(sections, 1):
        title = f"<b>{index}. {escape(display_russian(phrase.ru))}</b>\n" if len(sections) > 1 else ""
        if parts:
            rows = [
                f"<b>{compact(display_pronunciation(part.reading, thai=phrase.thai), 140)}</b>"
                f" — {compact(part.meaning, 350)}"
                for part in parts
            ]
        elif parts is None:
            rows = ["Не получилось разобрать. Попробуй ещё раз."]
        else:
            rows = ["Для этой реплики пока нет разбора."]
        for row_index, row in enumerate(rows):
            addition = f"\n\n{title}{row}" if row_index == 0 else f"\n{row}"
            if len((messages[-1] + addition).encode("utf-16-le")) // 2 > 4000:
                messages.append(f"{header}\n\n{title}{row}")
            else:
                messages[-1] += addition
    return messages


def tone_feedback(data: dict) -> list[str]:
    syllables = data.get("syllables")
    if not isinstance(syllables, list):
        return [NO_TONE]
    rows = []
    heard_arrows: set[str] = set()
    matches = unheard = 0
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
        elif want == got:
            matches += 1
        else:
            heard_arrows.update((want, got))
            rows.append(f"↻ <b>{label}{want}</b> · эталон {want}, услышала {got}")
    if not matches and not rows:
        return [NO_TONE]
    summary = f"<b>Ну-ка, сверим тоны</b>\n✓ Похоже: {matches}  ·  ↻ Повтори: {len(rows)}"
    if unheard:
        summary += f"  ·  ○ Не слышно: {unheard}"
    messages = [summary]
    for row in rows:
        if len(messages[-1]) + len(row) + 2 > 3500:
            messages.append(row)
        else:
            messages[-1] += f"\n{row}"
    if heard_arrows:
        legend = " · ".join(f"{arrow} {TONE_NAMES[arrow]}" for arrow in ARROWS if arrow in heard_arrows)
        messages[-1] += f"\n<i>{legend}</i>"
    if rows or unheard:
        tip = "Не гони. Сначала послушай меня: это подсказка по тонам, не экзамен."
    else:
        tip = "Все тоны похожи. Вот это уже звучит!"
    messages[-1] += f"\n\n<i>{tip}</i>"
    return messages
