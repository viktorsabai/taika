import re
from functools import lru_cache
from io import BytesIO
from unicodedata import category

from PIL import Image, ImageDraw, ImageFont, features

from .api import Phrase
from .config import ASSETS
from .presentation import ARROWS, reading, spaced_thai

THAI_LEADING = "เแโใไ"
# Dark variants of TaikaDynamicColors in the iOS app.
BACKGROUND = "#0D0D0F"
SURFACE = "#202025"
TEXT = "#FFFFFF"
SECONDARY = "#B3B3B3"
ACCENT = "#F25CA6"
STROKE = "#343438"


@lru_cache(maxsize=8)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)


def check_fonts(latin: str, thai: str) -> None:
    if not features.check_feature("raqm"):
        raise ValueError("Pillow needs RAQM to lay out Thai text")
    try:
        _font(latin, 40)
        _font(thai, 54)
        _wordmark()
    except OSError as exc:
        raise ValueError("Card fonts not found; configure TAIKA_LATIN_FONT and TAIKA_THAI_FONT") from exc


@lru_cache(maxsize=1)
def _wordmark() -> Image.Image:
    with Image.open(ASSETS / "TaikaWordmark@3x.png") as original:
        image = original.convert("RGBA")
        return image.resize((224, round(224 * image.height / image.width)), Image.Resampling.LANCZOS)


def _clusters(word: str) -> list[str]:
    clusters: list[str] = []
    for ch in word:
        if clusters and (category(ch).startswith("M") or ch == "ำ" or clusters[-1][-1] in THAI_LEADING):
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        candidate = f"{line} {word}" if line else word
        if draw.textlength(candidate, font=font) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
            line = ""
        for cluster in _clusters(word):
            if line and draw.textlength(line + cluster, font=font) > width:
                lines.append(line)
                line = ""
            line += cluster
    if line:
        lines.append(line)
    return lines


def render_card(phrase: Phrase | tuple[Phrase, ...], latin_path: str, thai_path: str) -> bytes:
    steps = (phrase,) if isinstance(phrase, Phrase) else phrase
    width, margin, x = 940, 28, 82
    label = _font(latin_path, 26)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    blocks = [[
        (_wrap(measure, text, font, width - 2 * x), font, leading, fill)
        for text, font, leading, fill in (
            (reading(item), _font(latin_path, 51), 68, TEXT),
            (item.ru, _font(latin_path, 39), 49, TEXT),
            (spaced_thai(item.thai), _font(thai_path, 37), 57, SECONDARY),
        )
    ] for item in steps]
    block_heights = [
        80 + sum(len(lines) * leading for lines, _, leading, _ in block) for block in blocks
    ]
    height = 188 + sum(block_heights)
    image = Image.new("RGB", (width, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((margin, margin, width - margin, height - margin),
                           radius=60, fill=SURFACE, outline=STROKE, width=2)
    wordmark = _wordmark()
    image.paste(wordmark, (x, 72), wordmark)
    draw.text((width - x, 94), "СПИКЕР", font=label, fill=SECONDARY, anchor="ra")
    y = 146
    for index, (block, block_height) in enumerate(zip(blocks, block_heights), 1):
        draw.line((x, y, width - x, y), fill=STROKE, width=2)
        top = y + 24
        title = f"{index:02} / {len(blocks):02}    КАК СКАЗАТЬ" if len(blocks) > 1 else "КАК СКАЗАТЬ"
        draw.text((x, top), title, font=label, fill=ACCENT, anchor="la")
        top += 44
        for row, (lines, font, leading, fill) in enumerate(block):
            for line in lines:
                if row == 0:
                    offset = float(x)
                    for segment in re.split(rf"([{ARROWS}])", line):
                        draw.text((offset, top), segment, font=font,
                                  fill=ACCENT if segment and segment in ARROWS else fill, anchor="la")
                        offset += draw.textlength(segment, font=font)
                else:
                    draw.text((x, top), line, font=font, fill=fill, anchor="la")
                top += leading
        y += block_height
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
