"""The shared holiday shelf: a winter window, wooden shelves, Christmas lights, and 25 presents.

Used by the present grid and the advent calendar. Art comes from assets/christmas
(shelf_background.png and presents/*.png). If a file is missing, a drawn stand-in is used instead.
"""

import json
import math
import random
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from .fonts import font

ROOT = Path(__file__).resolve().parents[2]
ASSET_DIR = ROOT / "assets" / "christmas"
BACKGROUND_FILE = ASSET_DIR / "shelf_background.png"
TEMPLATE_FILE = ASSET_DIR / "shelf_template.png"
SLOTS_FILE = ASSET_DIR / "shelf_slots.json"

COLS = 5
ROWS = 5
CELL = 180
HEADER = 90
WIDTH = COLS * CELL
HEIGHT = HEADER + ROWS * CELL
SPRITE = 160
# Top edge of each wooden shelf in shelf_background.png (measured from the supplied art).
PLANK_TOPS = (165, 320, 478, 633, 790)
HEADER_Y = 950  # the header sits on the dark wood base under the bottom shelf
PLANK_THICKNESS = 22
# How far below the plank's back edge a present's visible base sits. The plank's top surface runs
# about 25px from the back edge to the lit front lip, so 16 puts presents well onto the shelf.
PRESENT_SINK = 16
# Contents names used by the presents and calendar cogs, mapped to the asset names.
CONTENT_ALIASES = {
    "snowflakes": "snow",
    "gold_crate": "gold",
    "gold_fortune": "gold",
    "gold_divine": "gold",
    "gold_legendary": "gold",
    "krampus_shard": "gold",
}
INK = (248, 242, 230)

RED = (184, 28, 38)
RED_DARK = (110, 12, 22)
GOLD = (246, 196, 70)
GOLD_DARK = (168, 116, 28)
GREY = (120, 128, 150)
GREY_DARK = (70, 76, 94)
WOOD = (120, 74, 40)
WOOD_DARK = (70, 40, 22)
WOOD_LIGHT = (160, 108, 62)

CONTENT_COLOURS = {
    "coal": (28, 28, 32),
    "snow": (236, 246, 255),
    "ornament": (96, 178, 236),
    "crate": (150, 92, 44),
    "gold": GOLD,
}


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def slot_box(index: int) -> tuple:
    """(x, y, size) of the sprite for a present slot, counting left to right, top to bottom."""
    col, row = index % COLS, index // COLS
    x = col * CELL + (CELL - SPRITE) // 2
    y = PLANK_TOPS[row] + PRESENT_SINK - SPRITE
    return x, y, SPRITE


def _paint_window(img: Image.Image) -> None:
    draw = ImageDraw.Draw(img)
    # Night sky through the glass.
    for y in range(HEIGHT):
        t = y / HEIGHT
        draw.line((0, y, WIDTH, y), fill=(int(12 + 16 * t), int(28 + 30 * t), int(56 + 40 * t)))
    rng = random.Random(7)
    # Distant snowy hills.
    draw.polygon([(0, 560), (200, 470), (420, 540), (650, 450), (900, 520), (900, HEIGHT), (0, HEIGHT)], fill=(206, 220, 236))
    draw.polygon([(0, 640), (260, 580), (520, 650), (760, 590), (900, 630), (900, HEIGHT), (0, HEIGHT)], fill=(232, 240, 250))
    # Pine tree silhouettes on the hills.
    for x in range(40, WIDTH, 120):
        base = 600 + rng.randint(-20, 20)
        height = rng.randint(70, 110)
        draw.polygon([(x, base - height), (x - 26, base), (x + 26, base)], fill=(60, 84, 84))
        draw.rectangle((x - 4, base, x + 4, base + 12), fill=(60, 40, 30))
    # Falling snow.
    for _ in range(220):
        x, y = rng.randrange(WIDTH), rng.randrange(HEIGHT)
        r = rng.choice((1, 1, 2, 3))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(245, 250, 255))
    # Window frame: outer wood, mullion in the middle.
    draw.rectangle((0, 0, WIDTH - 1, HEIGHT - 1), outline=WOOD_DARK, width=34)
    draw.line((WIDTH // 2, 0, WIDTH // 2, HEIGHT), fill=WOOD_DARK, width=16)


def _paint_lights(img: Image.Image) -> None:
    draw = ImageDraw.Draw(img)
    colours = [(255, 80, 80), (255, 210, 90), (110, 220, 140), (110, 170, 255), (220, 120, 255)]
    for garland_y, amplitude in ((76, 10), (HEADER + CELL * 3 + 4, 12)):
        points = [(x, garland_y + amplitude * math.sin(x / 90)) for x in range(0, WIDTH + 1, 4)]
        draw.line(points, fill=(40, 60, 40), width=3)
        for i, x in enumerate(range(20, WIDTH, 60)):
            y = garland_y + amplitude * math.sin(x / 90)
            colour = colours[i % len(colours)]
            draw.ellipse((x - 8, y - 2, x + 8, y + 14), fill=colour, outline=(30, 20, 20))
            draw.ellipse((x - 3, y + 2, x + 1, y + 6), fill=(255, 255, 255))


def _paint_shelves(img: Image.Image) -> None:
    draw = ImageDraw.Draw(img)
    for row in range(ROWS):
        top = PLANK_TOPS[row]
        # Brackets under each plank.
        for x in (30, WIDTH - 90):
            draw.polygon([(x, top + PLANK_THICKNESS), (x + 60, top + PLANK_THICKNESS), (x + 30, top + PLANK_THICKNESS + 34)], fill=WOOD_DARK)
        draw.rectangle((20, top, WIDTH - 20, top + PLANK_THICKNESS), fill=WOOD, outline=WOOD_DARK, width=2)
        draw.rectangle((20, top, WIDTH - 20, top + 5), fill=WOOD_LIGHT)
        for gx in range(40, WIDTH - 40, 70):
            draw.line((gx, top + 8, gx + 30, top + PLANK_THICKNESS - 6), fill=WOOD_DARK, width=1)


def build_background() -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), (14, 20, 34))
    _paint_window(img)
    _paint_shelves(img)
    _paint_lights(img)
    return img


def export_assets() -> None:
    """Writes a template with numbered slots over the current background, and the slot map.

    Does not touch shelf_background.png, so painted art is never overwritten.
    """
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    template = _background().convert("RGB")
    draw = ImageDraw.Draw(template, "RGBA")
    for index in range(COLS * ROWS):
        x, y, size = slot_box(index)
        draw.rectangle((x, y, x + size, y + size), outline=(255, 255, 255, 200), width=2)
        draw.text((x + 6, y + 4), str(index + 1), fill=(255, 255, 255, 230), font=_font(18))
    template.save(TEMPLATE_FILE)
    slots = [{"index": index, "x": slot_box(index)[0], "y": slot_box(index)[1], "size": SPRITE} for index in range(COLS * ROWS)]
    SLOTS_FILE.write_text(json.dumps({"canvas": [WIDTH, HEIGHT], "slots": slots}, indent=2), encoding="utf-8")


_background_cache: Image.Image | None = None


def _background() -> Image.Image:
    global _background_cache
    if _background_cache is None:
        if BACKGROUND_FILE.exists():
            _background_cache = Image.open(BACKGROUND_FILE).convert("RGB").resize((WIDTH, HEIGHT))
        else:
            _background_cache = build_background()
    return _background_cache.copy()


def _star(cx: float, cy: float, radius: float) -> list:
    points = []
    for i in range(10):
        angle = math.radians(-90 + 36 * i)
        r = radius if i % 2 == 0 else radius * 0.45
        points.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return points


_sprite_cache: dict = {}


def _asset_sprite(name: str):
    """Loads a supplied present sprite, or None if it is not in assets/christmas/presents."""
    if name not in _sprite_cache:
        path = ASSET_DIR / "presents" / f"{name}.png"
        if path.exists():
            _sprite_cache[name] = Image.open(path).convert("RGBA").resize((SPRITE, SPRITE), Image.LANCZOS)
        else:
            _sprite_cache[name] = None
    return _sprite_cache[name]


def _sprite(state: str, golden: bool, contents: str, glow: bool) -> Image.Image:
    """Draws one present on a transparent SPRITE x SPRITE canvas, using supplied art when it exists."""
    contents = CONTENT_ALIASES.get(contents, contents)
    if state == "open":
        supplied = _asset_sprite("open_gold" if golden else f"open_{contents}")
    elif state == "locked":
        supplied = _asset_sprite("locked")
    else:
        supplied = _asset_sprite("closed_gold" if golden else "closed_red")
    if supplied is not None:
        if glow:
            base = Image.new("RGBA", (SPRITE, SPRITE), (0, 0, 0, 0))
            ImageDraw.Draw(base).ellipse((4, 4, SPRITE - 4, SPRITE - 4), fill=(255, 225, 120, 70))
            base.alpha_composite(supplied)
            return base
        return supplied.copy()
    s = SPRITE
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if glow:
        draw.ellipse((4, 4, s - 4, s - 4), fill=(255, 225, 120, 70))
    if state == "locked":
        body, dark, ribbon = GREY, GREY_DARK, (200, 206, 220)
    elif golden:
        body, dark, ribbon = GOLD, GOLD_DARK, RED
    else:
        body, dark, ribbon = RED, RED_DARK, GOLD
    pad = int(s * 0.16)
    if state == "open":
        _open_box(draw, s, pad, contents, golden)
        return img
    left, top = pad, pad + int(s * 0.12)
    right, bottom = s - pad, s - pad
    cx, cy = (left + right) // 2, (top + bottom) // 2
    rw = max(6, (right - left) // 9)
    draw.rectangle((left, top, right, bottom), fill=body, outline=dark, width=3)
    draw.rectangle((cx - rw // 2, top, cx + rw // 2, bottom), fill=ribbon)
    draw.rectangle((left, cy - rw // 2, right, cy + rw // 2), fill=ribbon)
    draw.ellipse((cx - rw * 3, top - rw * 2, cx - rw // 2, top + rw // 2), fill=ribbon, outline=dark, width=2)
    draw.ellipse((cx + rw // 2, top - rw * 2, cx + rw * 3, top + rw // 2), fill=ribbon, outline=dark, width=2)
    draw.ellipse((cx - rw, top - rw, cx + rw, top + rw), fill=ribbon, outline=dark, width=2)
    if state == "locked":
        draw.rectangle((cx - 14, cy - 6, cx + 14, cy + 16), fill=(90, 98, 120), outline=GREY_DARK, width=2)
        draw.arc((cx - 9, cy - 24, cx + 9, cy - 4), 180, 360, fill=(90, 98, 120), width=4)
    return img


def _open_box(draw: ImageDraw.ImageDraw, s: int, pad: int, contents: str, golden: bool) -> None:
    left, top = pad, pad + int(s * 0.30)
    right, bottom = s - pad, s - pad
    mid = (top + bottom) // 2
    draw.ellipse((left + 10, top - int(s * 0.14), right - 10, mid), fill=(60, 8, 14))
    cx, cy = (left + right) // 2, top - int(s * 0.06)
    size = int(s * 0.12)
    colour = GOLD if golden else CONTENT_COLOURS.get(contents, GOLD)
    if golden:
        draw.polygon(_star(cx, cy, size), fill=colour, outline=GOLD_DARK)
    elif contents == "coal":
        draw.ellipse((cx - size, cy - size // 2, cx + size, cy + size), fill=colour, outline=(70, 70, 78))
    else:
        draw.ellipse((cx - size, cy - size, cx + size, cy + size), fill=colour, outline=INK, width=2)
    body, dark = (GOLD, GOLD_DARK) if golden else (RED, RED_DARK)
    draw.rectangle((left, mid, right, bottom), fill=body, outline=dark, width=3)
    draw.polygon(
        [(left - 6, top + 6), (right - 14, top - 10), (right + 2, top + int(s * 0.06)), (left + 6, mid - 6)],
        fill=body,
        outline=dark,
    )


SHADOW_PAD = 24  # room around a sprite for its blurred shadow
HERO_SCALE = 1.2  # the day 25 present is this much larger than the others
LOCKED_SCALE = 0.9  # locked presents sit a little smaller, so ready and open ones stand out
# Brightness and colour kept on dimmed presents (1.0 is unchanged).
LOCKED_DIM = 0.78
MISSED_DIM = 0.5
GLOW_COLOURS = {
    "today": ((255, 206, 96), 235),  # warm gold: today's present
    "catchup": ((150, 200, 255), 190),  # cool ice blue: a missed day you can still open
}
TAG_PAPER = (246, 236, 210)
TAG_TODAY = (255, 222, 128)
TAG_MISSED = (196, 190, 178)
TAG_EDGE = (138, 98, 58)
TAG_INK = (150, 22, 32)
TWINE = (168, 132, 88)


def _composite(img: Image.Image, layer: Image.Image, x: int, y: int) -> None:
    """alpha_composite that crops whatever hangs off the canvas instead of refusing it."""
    left, top = max(x, 0), max(y, 0)
    right, bottom = min(x + layer.width, img.width), min(y + layer.height, img.height)
    if right <= left or bottom <= top:
        return
    img.alpha_composite(layer.crop((left - x, top - y, right - x, bottom - y)), (left, top))


def _solid_mask(sprite: Image.Image) -> Image.Image:
    """The present's own shape, ignoring faint glows."""
    return sprite.getchannel("A").point(lambda a: 255 if a > 100 else 0)


def _visible_box(sprite: Image.Image) -> tuple:
    return _solid_mask(sprite).getbbox() or (0, 0, sprite.width, sprite.height)


def _scaled(sprite: Image.Image, scale: float) -> Image.Image:
    if scale == 1:
        return sprite
    size = max(1, round(sprite.width * scale)), max(1, round(sprite.height * scale))
    return sprite.resize(size, Image.LANCZOS)


def _dim(sprite: Image.Image, amount: float) -> Image.Image:
    alpha = sprite.getchannel("A")
    rgb = ImageEnhance.Color(sprite.convert("RGB")).enhance(amount)
    rgb = ImageEnhance.Brightness(rgb).enhance(amount)
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out


def _shadow(sprite: Image.Image) -> Image.Image:
    """A soft shadow layer, SHADOW_PAD larger on each side than the sprite.

    Two parts: a faint blurred copy of the present nudged right and up, as if lit from the front left,
    and a darker blurred ellipse where the base meets the wood, so the present looks set down."""
    mask = _solid_mask(sprite)
    box = mask.getbbox()
    width, height = sprite.width + SHADOW_PAD * 2, sprite.height + SHADOW_PAD * 2
    if box is None:
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer = Image.new("L", (width, height), 0)
    layer.paste(mask.point(lambda a: a * 80 // 255), (SHADOW_PAD + 6, SHADOW_PAD - 3), mask)
    left, _top, right, bottom = box
    inset = (right - left) // 12
    ImageDraw.Draw(layer).ellipse(
        (SHADOW_PAD + left + inset - 4, SHADOW_PAD + bottom - 9, SHADOW_PAD + right - inset + 10, SHADOW_PAD + bottom + 8),
        fill=215,
    )
    layer = layer.filter(ImageFilter.GaussianBlur(4))
    shadow = Image.new("RGBA", (width, height), (20, 6, 2, 0))
    shadow.putalpha(layer)
    return shadow


def _glow(kind: str, box: tuple) -> tuple:
    """A soft halo behind a present. Returns (layer, x offset, y offset) relative to the sprite."""
    colour, strength = GLOW_COLOURS.get(kind, GLOW_COLOURS["today"])
    left, top, right, bottom = box
    cx, cy = (left + right) / 2, (top + bottom) / 2
    rx, ry = (right - left) * 0.7, (bottom - top) * 0.68
    pad = 40
    width, height = int(rx * 2 + pad * 2), int(ry * 2 + pad * 2)
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).ellipse((pad, pad, width - pad, height - pad), fill=strength)
    mask = mask.filter(ImageFilter.GaussianBlur(18))
    layer = Image.new("RGBA", (width, height), colour + (0,))
    layer.putalpha(mask)
    if kind == "today":
        # A few twinkles around today's present.
        draw = ImageDraw.Draw(layer)
        for fx, fy, r in ((0.18, 0.22, 7), (0.84, 0.3, 5), (0.12, 0.7, 4), (0.9, 0.72, 6), (0.5, 0.08, 5)):
            px, py = width * fx, height * fy
            draw.polygon(_star(px, py, r * 1.6), fill=(255, 248, 210, 235))
    return layer, int(cx - width / 2), int(cy - height / 2)


def _rosette() -> Image.Image:
    """A gold award rosette with two tails: marks a pick-a-gift day."""
    size = 64
    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy, r = 32, 24, 16
    # Tails.
    draw.polygon([(cx - 10, cy + 6), (cx - 2, cy + 8), (cx - 8, cy + 36), (cx - 13, cy + 30), (cx - 19, cy + 34)], fill=(200, 140, 34), outline=(120, 74, 14))
    draw.polygon([(cx + 2, cy + 8), (cx + 10, cy + 6), (cx + 19, cy + 34), (cx + 13, cy + 30), (cx + 8, cy + 36)], fill=(214, 156, 40), outline=(120, 74, 14))
    # Pleated edge, then the medal.
    pleats = [(cx + (r + 4 if i % 2 == 0 else r) * math.cos(math.radians(i * 15)), cy + (r + 4 if i % 2 == 0 else r) * math.sin(math.radians(i * 15))) for i in range(24)]
    draw.polygon(pleats, fill=(236, 178, 52), outline=(130, 80, 16))
    draw.ellipse((cx - r + 3, cy - r + 3, cx + r - 3, cy + r - 3), fill=(252, 214, 96), outline=(150, 96, 20), width=2)
    draw.polygon(_star(cx, cy, 9), fill=(190, 26, 40))
    shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    shadow.putalpha(layer.getchannel("A").point(lambda a: a * 110 // 255).filter(ImageFilter.GaussianBlur(2)))
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.alpha_composite(shadow, (2, 3))
    out.alpha_composite(layer)
    return out


def _tag(text: str, paper: tuple, angle: float) -> tuple:
    """A paper gift tag with a punched hole. Returns (image, hole position in the image)."""
    width, height, notch = 58, 34, 12
    scale = 3  # draw large, then shrink, for smooth edges
    big = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    w, h, n = width * scale, height * scale, notch * scale
    # Notched end on the right, where the hole is.
    outline = [(4, 4), (w - n, 4), (w - 4, h * 0.3), (w - 4, h * 0.7), (w - n, h - 4), (4, h - 4)]
    draw.polygon(outline, fill=paper + (255,), outline=TAG_EDGE + (255,), width=2 * scale)
    draw.line([(10 * scale, 9 * scale), (w - n - 6 * scale, 9 * scale)], fill=TAG_EDGE + (90,), width=scale)
    hole = (w - 11 * scale, h // 2)
    draw.ellipse((hole[0] - 3 * scale, hole[1] - 3 * scale, hole[0] + 3 * scale, hole[1] + 3 * scale), fill=(60, 40, 24, 255), outline=TAG_EDGE + (255,), width=scale)
    draw.text(((w - n) // 2 + 2 * scale, h // 2 + scale), text, font=font("bold", 19 * scale), fill=TAG_INK + (255,), anchor="mm")
    tag = big.resize((width, height), Image.LANCZOS)
    hole = (hole[0] / scale, hole[1] / scale)
    rotated = tag.rotate(angle, resample=Image.BICUBIC, expand=True)
    # Where the hole ends up after rotating about the centre (PIL turns counter-clockwise).
    vx, vy = hole[0] - width / 2, hole[1] - height / 2
    rad = math.radians(angle)
    hx = rotated.width / 2 + vx * math.cos(rad) + vy * math.sin(rad)
    hy = rotated.height / 2 - vx * math.sin(rad) + vy * math.cos(rad)
    shadow = Image.new("RGBA", rotated.size, (0, 0, 0, 0))
    shadow.putalpha(rotated.getchannel("A").point(lambda a: a * 120 // 255).filter(ImageFilter.GaussianBlur(2)))
    out = Image.new("RGBA", (rotated.width + 4, rotated.height + 4), (0, 0, 0, 0))
    out.alpha_composite(shadow, (3, 4))
    out.alpha_composite(rotated)
    return out, (hx, hy)


def _hang_tag(img: Image.Image, text: str, paper: tuple, x: int, y: int, box: tuple) -> None:
    """Ties a tag to the bow with twine so it hangs over the left side of the present."""
    left, top, right, bottom = box
    knot = (x + (left + right) / 2 - 4, y + top + (bottom - top) * 0.2)
    hole_at = (x + left + 8, y + top + (bottom - top) * 0.42)
    tag, (hx, hy) = _tag(text, paper, angle=16)
    draw = ImageDraw.Draw(img)
    sag = ((knot[0] + hole_at[0]) / 2 - 2, (knot[1] + hole_at[1]) / 2 + 6)
    draw.line([knot, sag, hole_at], fill=TWINE, width=2, joint="curve")
    _composite(img, tag, int(hole_at[0] - hx), int(hole_at[1] - hy))


def _hero_sprite(state: str) -> Image.Image:
    """The large golden day 25 present. Uses presents/day25.png when it exists."""
    if state == "open":
        base = _asset_sprite("open_gold")
    else:
        base = _asset_sprite("day25") or _asset_sprite("closed_gold")
    if base is None:
        base = _sprite("open" if state == "open" else "closed", True, "gold", False)
    return _scaled(base, HERO_SCALE)


def render_shelf(cells: list, header: str, tags: bool = False) -> bytes:
    """Draws the shelf and returns PNG bytes.

    cells is 25 dicts with these keys (all optional):
      state: "closed", "open", "locked" or "missed"
      golden, contents: which art an opened or closed present uses
      glow: "today", "catchup", True (same as "today") or False
      pick: True to add the gold rosette for a pick-a-gift day
      hero: True for the large golden present (day 25)
    tags: True hangs a paper tag with the number on each present. False prints plain numbers.
    """
    img = _background().convert("RGBA")
    draw = ImageDraw.Draw(img)
    draw.text((WIDTH // 2, HEADER_Y), header, fill=(255, 226, 150), font=font("festive", 44), anchor="mm", stroke_width=3, stroke_fill=(30, 16, 8))
    rosette = None
    for index, cell in enumerate(cells[: COLS * ROWS]):
        state = cell.get("state", "closed")
        sprite_state = "locked" if state == "missed" else state
        if cell.get("hero"):
            sprite = _hero_sprite(sprite_state)
            if state in ("locked", "missed"):
                sprite = _dim(sprite, 0.8 if state == "locked" else MISSED_DIM)
        else:
            sprite = _sprite(sprite_state, cell.get("golden", False), cell.get("contents", "crate"), False)
            if state == "locked":
                sprite = _dim(_scaled(sprite, LOCKED_SCALE), LOCKED_DIM)
            elif state == "missed":
                sprite = _dim(_scaled(sprite, LOCKED_SCALE), MISSED_DIM)
        box = _visible_box(sprite)
        col, row = index % COLS, index // COLS
        x = col * CELL + (CELL - sprite.width) // 2
        # Seat the visible base, not the transparent padding, on the plank.
        y = PLANK_TOPS[row] + PRESENT_SINK - box[3]

        glow = cell.get("glow")
        if glow:
            layer, gx, gy = _glow("today" if glow is True else glow, box)
            _composite(img, layer, x + gx, y + gy)
        _composite(img, _shadow(sprite), x - SHADOW_PAD, y - SHADOW_PAD)
        _composite(img, sprite, x, y)

        if cell.get("pick") and state != "open":
            rosette = rosette or _rosette()
            _composite(img, rosette, min(x + box[2] - 40, WIDTH - rosette.width - 4), y + box[3] - 66)

        if tags:
            paper = TAG_TODAY if glow in (True, "today") else TAG_MISSED if state == "missed" else TAG_PAPER
            _hang_tag(img, str(index + 1), paper, x, y, box)
        else:
            draw.text((x + 10, y + 8), str(index + 1), fill=INK, font=font("bold", 20), stroke_width=2, stroke_fill=(20, 20, 30))
    out = BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()
