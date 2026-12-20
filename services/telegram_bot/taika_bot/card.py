from functools import lru_cache
from io import BytesIO
from unicodedata import category

from PIL import Image, ImageDraw, ImageFont, features

from .api import Phrase

THAI_LEADING = "เแโใไ"


@lru_cache(maxsize=8)
def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.RAQM)


def check_fonts(latin: str, thai: str) -> None:
    if not features.check_feature("raqm"):
        raise ValueError("Pillow needs RAQM to lay out Thai text")
    try:
        _font(latin, 40)
        _font(thai, 54)
    except OSError as exc:
        raise ValueError("Card fonts not found; configure TAIKA_LATIN_FONT and TAIKA_THAI_FONT") from exc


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


def render_card(phrase: Phrase, latin_path: str, thai_path: str) -> bytes:
    width, margin, inner = 940, 80, 52
    label = _font(latin_path, 23)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    content = [
        ("СМЫСЛ", phrase.ru, _font(latin_path, 40), 58),
        ("ПО-ТАЙСКИ", phrase.thai, _font(thai_path, 54), 84),
        ("КАК СКАЗАТЬ", phrase.phonetic, _font(latin_path, 38), 56),
    ]
    x = margin + inner
    blocks = [
        (title, _wrap(measure, text, font, width - 2 * x), font, step)
        for title, text, font, step in content
    ]
    height = 230 + sum(94 + len(lines) * step for _, lines, _, step in blocks)
    image = Image.new("RGB", (width, height), "#EDF0E8")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((margin, 56, width - margin, height - 58), radius=42, fill="#FFFCF5")
    draw.text((x, 102), "Taika", font=_font(latin_path, 40), fill="#1D4435")
    y = 188
    for heading, lines, font, step in blocks:
        draw.line((x, y, width - x, y), fill="#D4DCD0", width=2)
        y += 25
        draw.text((x, y), heading, font=label, fill="#395F4F", anchor="lt")
        y += 42
        for line in lines:
            draw.text((x, y), line, font=font, fill="#142D26", anchor="lt")
            y += step
        y += 27
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
