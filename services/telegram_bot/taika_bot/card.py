import re
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Literal
from unicodedata import category

from PIL import Image, ImageChops, ImageDraw, ImageFont, features

from .api import Phrase
from .config import ASSETS, Config
from .presentation import ARROWS, display_russian, reading, spaced_thai

CardMode = Literal["say", "show"]
BOT_HANDLE = "@taikarusbot"

THAI_LEADING = "เแโใไ"
# Dark variants of TaikaDynamicColors in the iOS app.
BACKGROUND = "#0D0D0F"
SURFACE = "#202025"
TEXT = "#FFFFFF"
SECONDARY = "#B3B3B3"
STROKE = "#343438"
SHOW_SURFACE = "#FFF9FF"
SHOW_TEXT = "#21162A"
SHOW_SECONDARY = "#615368"
# Theme.Gradients.accentText (the default iOS «Пинки милки» accent).
PINK_MILK = ((255, 133, 217, 255), (250, 166, 235, 250), (230, 199, 255, 247))


@lru_cache(maxsize=8)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    if path == Path(path).name and not Path(path).suffix:
        for suffix in (".otf", ".ttf"):
            try:
                return ImageFont.truetype(path + suffix, size, layout_engine=ImageFont.Layout.RAQM)
            except OSError:
                continue
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)


def check_fonts(latin: str, thai: str, reading_path: str = Config.reading_font) -> None:
    if not features.check_feature("raqm"):
        raise ValueError("Pillow needs RAQM to lay out Thai text")
    try:
        _font(latin, 40)
        _font(reading_path, 51)
        _font(thai, 54)
        _wordmark()
    except OSError as exc:
        raise ValueError("Install the card fonts or configure TAIKA_LATIN_FONT, TAIKA_READING_FONT and TAIKA_THAI_FONT") from exc


@lru_cache(maxsize=2)
def _wordmark(width: int = 224) -> Image.Image:
    with Image.open(ASSETS / "TaikaWordmark@3x.png") as original:
        image = original.convert("RGBA")
        return image.resize((width, round(width * image.height / image.width)), Image.Resampling.LANCZOS)


@lru_cache(maxsize=64)
def pink_milk_gradient(width: int, height: int) -> Image.Image:
    """Interpolate the three SwiftUI stops from top leading to bottom trailing."""
    data = bytearray()
    dx, dy = width - 1, height - 1
    span = dx * dx + dy * dy or 1
    for y in range(height):
        for x in range(width):
            position = 2 * (x * dx + y * dy) / span
            stop = min(1, int(position))
            blend = position - stop
            data.extend(round(a + (b - a) * blend) for a, b in zip(PINK_MILK[stop], PINK_MILK[stop + 1]))
    return Image.frombytes("RGBA", (width, height), bytes(data))


def _draw_accent(image: Image.Image, x: float, y: int, text: str, font: ImageFont.FreeTypeFont) -> None:
    left, top, right, bottom = font.getbbox(text, anchor="la")
    if right <= left or bottom <= top:
        return
    size = (right - left, bottom - top)
    mask = Image.new("L", size)
    ImageDraw.Draw(mask).text((-left, -top), text, font=font, anchor="la", fill=255)
    ink = pink_milk_gradient(*size)
    image.paste(ink, (round(x) + left, y + top), ImageChops.multiply(mask, ink.getchannel("A")))


def _clusters(word: str) -> list[str]:
    clusters: list[str] = []
    for ch in word:
        if clusters and (category(ch).startswith("M") or ch == "ำ" or clusters[-1][-1] in THAI_LEADING):
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def _wrap(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int, *, thai: bool = False
) -> list[str]:
    # Thai dictionary boundaries are line-break opportunities, not printed spaces.
    chunks = ((part, index == 0)
              for word in text.split()
              for index, part in enumerate(spaced_thai(word).split() if thai else (word,)))
    lines: list[str] = []
    line = ""
    for word, starts_word in chunks:
        gap = " " if starts_word else ""
        candidate = f"{line}{gap}{word}" if line else word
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


def render_card(
    phrase: Phrase | tuple[Phrase, ...], latin_path: str, thai_path: str, reading_path: str = Config.reading_font,
    *, mode: CardMode = "say",
) -> bytes:
    steps = (phrase,) if isinstance(phrase, Phrase) else phrase
    show = mode == "show"
    width, margin, x = 940, 28, 82
    label, handle = _font(latin_path, 26), _font(latin_path, 30)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    blocks = []
    for item in steps:
        ru = display_russian(item.ru)
        if show:
            thai = " ".join(item.thai.split())
            thai_font = _font(thai_path, 96)
            # Keep short phrases on one line if a small reduction is enough.
            span = measure.textlength(thai, font=thai_font)
            if span > width - 2 * x:
                fit = int(thai_font.size * (width - 2 * x - 4) / span)
                if fit >= 76:
                    thai_font = _font(thai_path, fit)
            rows = (
                (thai, thai_font, thai_font.size + 40, SHOW_TEXT, True),
                (ru, _font(latin_path, 36), 50, SHOW_SECONDARY, False),
            )
        else:
            rows = (
                (reading(item), _font(reading_path, 51), 68, TEXT, False),
                (ru, _font(latin_path, 39), 49, TEXT, False),
                (spaced_thai(item.thai), _font(thai_path, 37), 57, SECONDARY, False),
            )
        blocks.append([
            (_wrap(measure, text, font, width - 2 * x, thai=thai), font, leading, fill)
            for text, font, leading, fill, thai in rows
        ])
    label_height = 44 if not show or len(steps) > 1 else 0
    block_heights = [
        36 + label_height + sum(len(lines) * leading for lines, _, leading, _ in block) for block in blocks
    ]
    height = (164 if show else 188) + sum(block_heights)
    image = Image.new("RGB", (width, height), SHOW_SURFACE if show else BACKGROUND)
    draw = ImageDraw.Draw(image)
    wordmark = _wordmark(154 if show else 224)
    if show:
        # Branding belongs in the footer; the Thai reader sees the phrase first.
        footer = height - 90
        draw.rounded_rectangle((x, footer - 9, x + wordmark.width + 34, footer + wordmark.height + 9),
                               radius=15, fill=SURFACE)
        image.paste(wordmark, (x + 17, footer), wordmark)
        draw.text((width - x, footer + 12), BOT_HANDLE, font=handle, fill=SHOW_SECONDARY, anchor="ra")
    else:
        draw.rounded_rectangle((margin, margin, width - margin, height - margin),
                               radius=60, fill=SURFACE, outline=STROKE, width=2)
        image.paste(wordmark, (x, 72), wordmark)
        draw.text((width - x, 94), BOT_HANDLE, font=handle, fill=SECONDARY, anchor="ra")
    y = 28 if show else 146
    for index, (block, block_height) in enumerate(zip(blocks, block_heights), 1):
        top = y + 24
        if not show:
            title = f"РЕПЛИКА {index} ИЗ {len(blocks)}" if len(blocks) > 1 else "КАК СКАЗАТЬ"
            _draw_accent(image, x, top, title, label)
        elif len(blocks) > 1:
            draw.text((x, top), f"{index} / {len(blocks)}", font=label, fill=SHOW_SECONDARY)
        top += label_height
        for row, (lines, font, leading, fill) in enumerate(block):
            for line in lines:
                if row == 0 and not show:
                    offset = float(x)
                    for segment in re.split(rf"([{ARROWS}])", line):
                        if segment and segment in ARROWS:
                            _draw_accent(image, offset, top, segment, font)
                        else:
                            draw.text((offset, top), segment, font=font, fill=fill, anchor="la")
                        offset += draw.textlength(segment, font=font)
                else:
                    draw.text((x, top), line, font=font, fill=fill, anchor="la")
                top += leading
        y += block_height
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
