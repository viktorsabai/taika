import re
from dataclasses import dataclass

from .api import Phrase

DIALOGUE_TTL = 20 * 60
DIALOGUE_TURNS = 8
DIALOGUE_HINTS = 8
OPENING = Phrase("Привет! Как дела?", "สวัสดีค่ะ สบายดีไหมคะ", "са↓-ват↓-ди→ кха↘ са↓-бай→-ди→ май↗ кха↗")
_THAI_LETTER = re.compile(r"[ก-ฮ]")


def has_thai(text: str) -> bool:
    return bool(_THAI_LETTER.search(text))


@dataclass(frozen=True)
class Dialogue:
    id: str
    latest: Phrase = OPENING
    history: tuple[tuple[str, str], ...] = ()
    hint: Phrase | None = None
    help_pending: bool = False
    hints_used: int = 0
    last_input: int = 0
    updated_at: float = 0
