"""Draws the Christmas shop: supplies on the left of a wooden counter, theme banners below, balance at the foot."""

from functools import lru_cache
from io import BytesIO
from pathlib import Path
import random

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from ..fonts import font
from .logic import CATALOGUE

ROOT = Path(__file__).resolve().parents[3]
ART = ROOT / "assets" / "christmas"
THEME_ART = ROOT / "assets" / "profile_themes"

WIDTH = 900
COAL_H = 76  # coal exchange card height
HEADER = 118
CARD_W, CARD_H = 200, 150
THEME_W, THEME_H = 272, 196
GOLD = (255, 214, 120)
INK = (250, 244, 232)
MUTED = (214, 196, 170)
WOOD_EDGE = (120, 74, 36)


def _rgba(path: Path):
    try:
        return Image.open(path).convert("RGBA")
    except OSError:
        return None


@lru_cache(maxsize=32)
def _icon(name: str, size: int):
    """Item icon. The mystery crate and reset potion are drawn from the art we have."""
    if name == "mystery":
        base = _rgba(ART / "rewards" / "crate_common.png")
        if base is None:
            return None
        rgb = ImageEnhance.Color(base.convert("RGB")).enhance(0.2).convert("RGBA")
        tint = Image.new("RGBA", base.size, (150, 90, 230, 0))
        tint.putalpha(base.getchannel("A").point(lambda a: a * 110 // 255))
        rgb.alpha_composite(tint)
        rgb.putalpha(base.getchannel("A"))
        draw = ImageDraw.Draw(rgb)
        draw.text((base.width // 2, base.height // 2 + 4), "?", font=font("title", 64), fill=(255, 240, 255), anchor="mm", stroke_width=4, stroke_fill=(60, 20, 90))
        image = rgb
    elif name == "resetpotion":
        base = _rgba(ART / "rewards" / "pet_xp_potion.png")
        if base is None:
            return None
        hsv = base.convert("RGB").convert("HSV")
        h, s, v = hsv.split()
        h = h.point(lambda x: (x + 85) % 256)  # shift the potion to green
        image = Image.merge("HSV", (h, s, v)).convert("RGBA")
        image.putalpha(base.getchannel("A"))
    else:
        image = _rgba(ART / name)
        if image is None:
            return None
    box = image.getchannel("A").getbbox()
    if box:
        image = image.crop(box)
    image.thumbnail((size, size), Image.LANCZOS)
    return image


@lru_cache(maxsize=8)
def _theme_thumb(key: str, size: tuple):
    art = _rgba(THEME_ART / f"{key}.png")
    if art is None:
        return None
    return ImageOps.fit(art, size, method=Image.LANCZOS)


@lru_cache(maxsize=1)
def _plain(name: str) -> str:
    """The name without emojis and symbols the font can't draw (they'd show as boxes)."""
    kept = "".join(ch for ch in name if ord(ch) < 0x2190 and not 0xFE00 <= ord(ch) <= 0xFE0F)
    return " ".join(kept.split()) or "You"


def _snowflake():
    return _icon("rewards/snowflake.png", 26)


def _backdrop(height: int) -> Image.Image:
    """The shelf art, blurred and darkened, so the shop sits in the same room as the advent shelf."""
    shelf = _rgba(ART / "shelf_background.png")
    if shelf is None:
        image = Image.new("RGBA", (WIDTH, height), (36, 22, 16, 255))
    else:
        image = ImageOps.fit(shelf, (WIDTH, height), centering=(0.5, 0.2)).filter(ImageFilter.GaussianBlur(7))
        image = ImageEnhance.Brightness(image).enhance(0.42)
    rng = random.Random(4)
    draw = ImageDraw.Draw(image)
    for _ in range(140):
        x, y, r = rng.uniform(0, WIDTH), rng.uniform(0, height), rng.choice((1, 1, 1.5, 2))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(255, 255, 255, rng.randint(60, 150)))
    return image


def _panel(image: Image.Image, box: tuple, outline=(214, 166, 86), fill=(24, 14, 10, 205), radius=16, width=2):
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    shadow_box = (box[0] + 4, box[1] + 6, box[2] + 4, box[3] + 6)
    draw.rounded_rectangle(shadow_box, radius=radius, fill=(0, 0, 0, 120))
    layer = layer.filter(ImageFilter.GaussianBlur(5))
    ImageDraw.Draw(layer).rounded_rectangle(box, radius=radius, fill=fill, outline=outline + (255,), width=width)
    image.alpha_composite(layer)


def _price(draw: ImageDraw.ImageDraw, image: Image.Image, x: int, y: int, amount: int, anchor_centre: bool = True):
    """Draws the price with a snowflake icon, centred on x."""
    text = f"{amount:,}"
    price_font = font("bold", 22)
    flake = _snowflake()
    text_w = draw.textlength(text, font=price_font)
    total = text_w + (30 if flake else 0)
    left = x - total / 2 if anchor_centre else x
    if flake:
        image.alpha_composite(flake, (int(left), int(y - flake.height / 2)))
        left += 30
    draw.text((left, y), text, font=price_font, fill=GOLD, anchor="lm", stroke_width=2, stroke_fill=(30, 16, 8))


def _section(draw: ImageDraw.ImageDraw, y: int, title: str):
    draw.text((WIDTH // 2, y), title, font=font("festive", 34), fill=GOLD, anchor="mm", stroke_width=2, stroke_fill=(30, 16, 8))
    half = draw.textlength(title, font=font("festive", 34)) / 2 + 24
    draw.line((60, y, WIDTH // 2 - half, y), fill=WOOD_EDGE + (255,), width=2)
    draw.line((WIDTH // 2 + half, y, WIDTH - 60, y), fill=WOOD_EDGE + (255,), width=2)


def render_shop(balance: int, owned_themes: set, player: str, test_mode: bool, coal: int = 0) -> bytes:
    supplies = [item for item in CATALOGUE if item.kind == "column"]
    themes = [item for item in CATALOGUE if item.kind == "theme"]
    trades = [item for item in CATALOGUE if item.currency == "coal"]
    rows = (len(supplies) + 3) // 4
    supplies_top = HEADER + 46
    themes_title = supplies_top + rows * (CARD_H + 16) + 22
    themes_top = themes_title + 34
    coal_title = themes_top + THEME_H + 22
    coal_top = coal_title + 34
    footer_top = coal_top + (COAL_H + 22 if trades else 0)
    height = footer_top + 64

    image = _backdrop(height)
    draw = ImageDraw.Draw(image)

    # Header: a wooden sign with the shop name.
    _panel(image, (150, 18, WIDTH - 150, HEADER - 10), outline=(232, 186, 98), fill=(92, 34, 22, 235), radius=20, width=3)
    draw = ImageDraw.Draw(image)
    draw.text((WIDTH // 2, 58), "The Christmas Shop", font=font("festive", 52), fill=GOLD, anchor="mm", stroke_width=3, stroke_fill=(40, 12, 8))
    draw.text((WIDTH // 2, 94), "SPEND YOUR SNOWFLAKES", font=font("bold", 15), fill=MUTED, anchor="mm")

    _section(draw, supplies_top - 22, "Crates & Supplies")
    for index, item in enumerate(supplies):
        row, col = divmod(index, 4)
        in_row = min(4, len(supplies) - row * 4)
        row_left = (WIDTH - (in_row * CARD_W + (in_row - 1) * 16)) // 2
        x = row_left + col * (CARD_W + 16)
        y = supplies_top + row * (CARD_H + 16)
        _panel(image, (x, y, x + CARD_W, y + CARD_H))
        draw = ImageDraw.Draw(image)
        icon = _icon(item.icon, 74)
        if icon is not None:
            image.alpha_composite(icon, (x + (CARD_W - icon.width) // 2, y + 12 + (74 - icon.height) // 2))
        draw.text((x + 12, y + 10), str(item.number), font=font("bold", 16), fill=MUTED)
        draw.text((x + CARD_W // 2, y + 104), item.name, font=font("bold", 17), fill=INK, anchor="mm")
        _price(draw, image, x + CARD_W // 2, y + 130, item.price)

    _section(draw, themes_title, "Profile Themes")
    gap = (WIDTH - len(themes) * THEME_W) // (len(themes) + 1)
    for index, item in enumerate(themes):
        x = gap + index * (THEME_W + gap)
        y = themes_top
        owned = item.target in owned_themes
        _panel(image, (x, y, x + THEME_W, y + THEME_H), outline=(120, 200, 140) if owned else (214, 166, 86))
        draw = ImageDraw.Draw(image)
        thumb = _theme_thumb(item.icon, (THEME_W - 16, 88))
        if thumb is not None:
            mask = Image.new("L", thumb.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, thumb.width - 1, thumb.height - 1), radius=10, fill=255)
            image.paste(thumb, (x + 8, y + 8), mask)
        draw.text((x + 14, y + 14), str(item.number), font=font("bold", 16), fill=INK, stroke_width=2, stroke_fill=(10, 10, 16))
        draw.text((x + THEME_W // 2, y + 116), item.name, font=font("festive", 28), fill=INK, anchor="mm", stroke_width=1, stroke_fill=(20, 10, 8))
        draw.text((x + THEME_W // 2, y + 146), item.blurb, font=font("text", 13), fill=MUTED, anchor="mm")
        if owned:
            draw.rounded_rectangle((x + THEME_W // 2 - 52, y + 160, x + THEME_W // 2 + 52, y + 186), radius=13, fill=(70, 150, 96))
            draw.text((x + THEME_W // 2, y + 173), "OWNED", font=font("bold", 15), fill=(240, 255, 240), anchor="mm")
        else:
            _price(draw, image, x + THEME_W // 2, y + 174, item.price)

    # Coal exchange: wide cards, coal price on the right.
    if trades:
        _section(draw, coal_title, "Coal Exchange")
        width = (WIDTH - 120 - 16 * (len(trades) - 1)) // len(trades)
        for index, item in enumerate(trades):
            x = 60 + index * (width + 16)
            _panel(image, (x, coal_top, x + width, coal_top + COAL_H), outline=(150, 150, 160))
            draw = ImageDraw.Draw(image)
            icon = _icon(item.icon, 52)
            if icon is not None:
                image.alpha_composite(icon, (x + 14, coal_top + (COAL_H - icon.height) // 2))
            draw.text((x + 76, coal_top + 24), f"{item.number}. {item.name}", font=font("bold", 18), fill=INK, anchor="lm")
            draw.text((x + 76, coal_top + 50), item.blurb, font=font("text", 14), fill=MUTED, anchor="lm")
            draw.text((x + width - 16, coal_top + COAL_H // 2), f"{item.price} coal", font=font("bold", 20), fill=(205, 205, 215), anchor="rm")

    # Footer: the player's balance.
    _panel(image, (60, footer_top, WIDTH - 60, footer_top + 48), radius=14)
    draw = ImageDraw.Draw(image)
    label = f"{_plain(player)}: {balance:,} snowflakes · {coal} coal" + ("  (test wallet)" if test_mode else "")
    flake = _snowflake()
    label_font = font("bold", 20)
    width = draw.textlength(label, font=label_font) + (32 if flake else 0)
    left = (WIDTH - width) / 2
    if flake:
        image.alpha_composite(flake, (int(left), footer_top + 24 - flake.height // 2))
        left += 32
    draw.text((left, footer_top + 24), label, font=label_font, fill=INK, anchor="lm")

    out = BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
