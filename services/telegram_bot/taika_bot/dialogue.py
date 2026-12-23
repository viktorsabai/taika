import re
from dataclasses import dataclass
from random import choice

from .api import Phrase

DIALOGUE_TTL = 20 * 60
DIALOGUE_TURNS = 8
DIALOGUE_HINTS = 8
# The original opener is also the starting context for legacy sessions.
OPENING = Phrase("Привет! Как дела?", "สวัสดีค่ะ สบายดีไหมคะ", "са↓-ват↓-ди→ кха↘ са↓-бай→-ди→ май↗ кха↑")
OPENINGS = (
    OPENING,
    Phrase("Уже ел?", "กินข้าวหรือยังคะ", "кин→ кхау↘ ры↗ янг→ кха↑"),
    Phrase("Куда идёшь?", "ไปไหนคะ", "пай→ най↗ кха↑"),
    Phrase("Чем занимаешься?", "ทำอะไรอยู่คะ", "там→ а↓-рай→ ю↓ кха↑"),
)
_THAI_LETTER = re.compile(r"[ก-ฮ]")
_THAI_NAME_QUESTION = re.compile(
    r"ชื่อ\s*(?:ว่า\s*)?(?:อะไร|ไหน)|(?:ที่|แถว|ตรง)\s*ไหน|"
    r"(?:หาด|เกาะ|เมือง|ร้าน|โรงแรม|ย่าน|จังหวัด|ตลาด|ถนน)\s*(?:ไหน|อะไร)"
)
_RU_NAME_QUESTION = re.compile(
    r"\b(?:где|куда|откуда|как (?:(?:тебя|вас) )?(?:зовут|называется))\b|"
    r"\b(?:что за|как(?:ой|ая|ое|ие|ую|ом|ого|их))\s+"
    r"(?:пляж|отел|остров|район|город|ресторан|кафе|рынок|улиц|мест|деревн|провинц|имен|имя)",
    re.I,
)


def choose_opening(previous_thai: str | None) -> Phrase:
    return choice(tuple(phrase for phrase in OPENINGS if phrase.thai != previous_thai))


def has_thai(text: str) -> bool:
    return bool(_THAI_LETTER.search(text))


def expects_name(question: Phrase) -> bool:
    return bool(_THAI_NAME_QUESTION.search(question.thai) or _RU_NAME_QUESTION.search(question.ru))


def looks_like_name(text: str) -> bool:
    # Accept a short name as-is, not a long utterance in the wrong language.
    return (
        0 < len(text) <= 64 and len(text.split()) <= 8 and any(ch.isalpha() for ch in text)
        and all(ch.isalnum() or ch in " .,'’&-–/" for ch in text)
    )


def recognition_prompt(question: Phrase) -> str:
    return (
        "ถอดเสียงคำตอบภาษาไทยตามที่ได้ยินเท่านั้น ไม่พูดซ้ำคำถาม ไม่เติมคำที่ไม่ได้ยิน "
        "ชื่อคนหรือชื่อสถานที่ให้คงการสะกดตามเสียง จะใช้ตัวอักษรละตินก็ได้ "
        f"คำถามก่อนหน้า: {question.thai}"
    )


@dataclass(frozen=True)
class Dialogue:
    id: str
    latest: Phrase = OPENING
    opening_thai: str = OPENING.thai
    history: tuple[tuple[str, str], ...] = ()
    hint: Phrase | None = None
    help_pending: bool = False
    hints_used: int = 0
    last_input: int = 0
    updated_at: float = 0
