"""The Krampus tracker board: night-forest backdrop, Krampus, a snow-capped candy-cane health bar,
and a plaque for each team.

Art comes from assets/christmas/krampus. Missing files fall back to drawn stand-ins.
"""

import math
import random
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from ..fonts import font
from .logic import ENDED, MAX_HP, TEAM_NAMES, VULNERABLE_HP

ASSETS = Path(__file__).resolve().parents[3] / "assets" / "christmas"

WIDTH = 900
HEIGHT = 420
INK = (248, 242, 230)
GOLD = (255, 214, 120)
GOLD_DEEP = (196, 140, 40)
FROST = (214, 228, 245)
SHADOW = (12, 8, 14)

# Bar geometry (right-hand panel).
BAR_LEFT, BAR_RIGHT = 392, 862
BAR_TOP, BAR_BOTTOM = 140, 182
BAR_RADIUS = (BAR_BOTTOM - BAR_TOP) // 2
FRAME = 4

TEAM_STYLE = {
    TEAM_NAMES[0]: {"colour": (150, 205, 255), "icon": "rewards/snowflake.png"},
    TEAM_NAMES[1]: {"colour": (232, 156, 86), "icon": "presents/closed_red.png"},
}
STRIPES = {
    # phase -> (stripe colour, gap colour)
    "ticking": ((200, 30, 46), (246, 240, 234)),
    "vulnerable": ((240, 180, 50), (255, 236, 170)),
    "final": ((240, 180, 50), (255, 236, 170)),
    "escaped": ((240, 180, 50), (255, 236, 170)),
}
# Finale bar colours by health left: above half, a quarter to half, under a quarter.
FINALE_STRIPES = (
    (0.5, ((46, 160, 80), (206, 242, 214))),
    (0.25, ((240, 180, 50), (255, 236, 170))),
    (0.0, ((214, 36, 40), (255, 196, 186))),
)


def _finale_stripes(share: float) -> tuple:
    for floor, colours in FINALE_STRIPES:
        if share > floor:
            return colours
    return FINALE_STRIPES[-1][1]


SUBTITLE = {
    "ticking": "GROWING STRONGER",
    "vulnerable": "WEAKENED · AWAITING THE FINALE",
    "final": "THE FINALE IS LIVE",
    "defeated": "DEFEATED",
    "escaped": "HE GOT AWAY · TIME RAN OUT",
}

_cache: dict = {}


def _load(relative: str, size: tuple | None = None):
    key = (relative, size)
    if key not in _cache:
        path = ASSETS / relative
        if path.exists():
            image = Image.open(path).convert("RGBA")
            if size:
                image = image.resize(size, Image.LANCZOS)
            _cache[key] = image
        else:
            _cache[key] = None
    image = _cache[key]
    return image.copy() if image is not None else None


# ---- backdrop and Krampus ------------------------------------------------


def _backdrop() -> Image.Image:
    image = _load("krampus/tracker_background.png", (WIDTH, HEIGHT))
    if image is None:
        image = Image.new("RGBA", (WIDTH, HEIGHT), (14, 20, 34, 255))
    # Darken the right side so the panel reads clearly over the forest.
    ramp = [int(max(0.0, min(1.0, (x - 300) / 260)) * 165) for x in range(WIDTH)]
    row = Image.new("L", (WIDTH, 1))
    row.putdata(ramp)
    shade = Image.new("RGBA", (WIDTH, HEIGHT), SHADOW + (255,))
    shade.putalpha(row.resize((WIDTH, HEIGHT)))
    image.alpha_composite(shade)
    return image


def _glow(size: tuple, box: tuple, colour: tuple, blur: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).ellipse(box, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(blur))
    layer = Image.new("RGBA", size, colour + (0,))
    layer.putalpha(mask.point(lambda value: int(value * colour_alpha(colour))))
    return layer


def colour_alpha(colour: tuple) -> float:
    return 0.85 if len(colour) == 3 else colour[3] / 255


def _embers(image: Image.Image, seed: int) -> None:
    rng = random.Random(seed)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for _ in range(42):
        x = rng.randint(30, 340)
        y = rng.randint(40, 400)
        r = rng.choice((1, 2, 2, 3))
        draw.ellipse((x - r, y - r, x + r, y + r), fill=(255, rng.randint(120, 190), 60, rng.randint(150, 240)))
    glow = layer.filter(ImageFilter.GaussianBlur(3))
    image.alpha_composite(glow)
    image.alpha_composite(layer)


def _krampus(image: Image.Image, phase: str) -> None:
    weakened = phase in ("vulnerable", "final", "escaped")
    aura = (255, 120, 40) if weakened else (150, 20, 30)
    image.alpha_composite(_glow(image.size, (40, 70, 330, 400), aura, 46))
    sprite = _load("krampus/krampus_vulnerable.png" if weakened else "krampus/krampus_normal.png", (360, 360))
    if sprite is None:
        _krampus_stand_in(ImageDraw.Draw(image), 190, 230, weakened)
    else:
        if phase == "defeated":
            alpha = sprite.getchannel("A")
            rgb = ImageEnhance.Brightness(ImageEnhance.Color(sprite.convert("RGB")).enhance(0.15)).enhance(0.6)
            sprite = rgb.convert("RGBA")
            sprite.putalpha(alpha)
        image.alpha_composite(sprite, (10, 40))
    if weakened:
        _embers(image, seed=25)
    if phase == "defeated":
        _stamp(image, "DEFEATED", (190, 250))
    elif phase == "escaped":
        _stamp(image, "ESCAPED", (190, 250))


def _krampus_stand_in(draw: ImageDraw.ImageDraw, cx: int, cy: int, weakened: bool) -> None:
    body = (120, 60, 40) if weakened else (88, 40, 36)
    draw.ellipse((cx - 70, cy - 30, cx + 70, cy + 110), fill=body, outline=(40, 16, 14), width=3)
    draw.ellipse((cx - 40, cy - 90, cx + 40, cy - 10), fill=(190, 150, 120), outline=(40, 16, 14), width=3)
    draw.polygon([(cx - 40, cy - 70), (cx - 70, cy - 110), (cx - 30, cy - 86)], fill=(60, 40, 34))
    draw.polygon([(cx + 40, cy - 70), (cx + 70, cy - 110), (cx + 30, cy - 86)], fill=(60, 40, 34))
    eye = (255, 220, 90) if weakened else (220, 60, 40)
    draw.ellipse((cx - 22, cy - 56, cx - 8, cy - 42), fill=eye)
    draw.ellipse((cx + 8, cy - 56, cx + 22, cy - 42), fill=eye)


def _stamp(image: Image.Image, text: str, centre: tuple) -> None:
    title = font("krampus", 52)
    layer = Image.new("RGBA", (330, 100), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((8, 14, 322, 86), radius=12, outline=(220, 40, 50, 230), width=6)
    draw.text((165, 50), text, font=title, fill=(230, 50, 60, 240), anchor="mm")
    layer = layer.rotate(12, resample=Image.BICUBIC, expand=True)
    image.alpha_composite(layer, (centre[0] - layer.width // 2, centre[1] - layer.height // 2))


# ---- title ribbon ---------------------------------------------------------


def _ribbon(image: Image.Image, phase: str) -> None:
    draw = ImageDraw.Draw(image)
    left, right, top, bottom = 420, 834, 20, 78
    notch = 18
    mid = (top + bottom) // 2 + 11
    tail_top, tail_bottom = top + 12, bottom + 10
    # Notched tails peeking out behind each end of the banner.
    draw.polygon(
        [(left - 34, tail_top), (left + 10, tail_top), (left + 10, tail_bottom), (left - 34, tail_bottom), (left - 34 + notch, mid)],
        fill=(120, 14, 26),
    )
    draw.polygon(
        [(right - 10, tail_top), (right + 34, tail_top), (right + 34 - notch, mid), (right + 34, tail_bottom), (right - 10, tail_bottom)],
        fill=(120, 14, 26),
    )
    draw.rounded_rectangle((left, top, right, bottom), radius=8, fill=(178, 24, 40), outline=GOLD_DEEP, width=3)
    draw.line((left + 10, top + 7, right - 10, top + 7), fill=(214, 70, 82), width=2)
    centre = (left + right) // 2
    draw.text((centre, (top + bottom) // 2 + 1), "KRAMPUS", font=font("krampus", 46), fill=GOLD, anchor="mm", stroke_width=2, stroke_fill=(70, 8, 16))
    draw.text((centre, bottom + 18), SUBTITLE.get(phase, ""), font=font("bold", 15), fill=FROST, anchor="mm", stroke_width=2, stroke_fill=SHADOW)


# ---- health bar -----------------------------------------------------------


def _stripes(width: int, height: int, colours: tuple, stripe: int = 16) -> Image.Image:
    band, gap = colours
    tile = Image.new("RGBA", (width, height), gap + (255,))
    draw = ImageDraw.Draw(tile)
    for x0 in range(-height, width + height, stripe * 2):
        draw.polygon([(x0, height), (x0 + stripe, height), (x0 + stripe + height, 0), (x0 + height, 0)], fill=band + (255,))
    # Gloss along the top third.
    gloss = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    ImageDraw.Draw(gloss).rectangle((0, 0, width, height // 3), fill=(255, 255, 255, 60))
    tile.alpha_composite(gloss)
    return tile


def _snowflake(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill: tuple, width: int = 3) -> None:
    for i in range(6):
        angle = math.radians(60 * i)
        ex, ey = cx + r * math.cos(angle), cy + r * math.sin(angle)
        draw.line((cx, cy, ex, ey), fill=fill, width=width)
        for side in (-1, 1):
            branch = angle + side * math.radians(40)
            bx, by = cx + 0.6 * r * math.cos(angle), cy + 0.6 * r * math.sin(angle)
            draw.line((bx, by, bx + 0.35 * r * math.cos(branch), by + 0.35 * r * math.sin(branch)), fill=fill, width=max(1, width - 1))


def _health_bar(image: Image.Image, hp: int, phase: str, max_hp: int = MAX_HP, weak_hp: int = VULNERABLE_HP) -> None:
    finale = phase in ("final", "defeated", "escaped")  # these only happen in the finale
    if finale:
        max_hp = weak_hp  # in the finale the bar is just the finale health, draining from full
    max_hp = max(1, max_hp)
    draw = ImageDraw.Draw(image)
    inner = (BAR_LEFT + FRAME, BAR_TOP + FRAME, BAR_RIGHT - FRAME, BAR_BOTTOM - FRAME)
    inner_w, inner_h = inner[2] - inner[0], inner[3] - inner[1]

    # Frosted frame and dark well.
    draw.rounded_rectangle((BAR_LEFT - 2, BAR_TOP - 2, BAR_RIGHT + 2, BAR_BOTTOM + 2), radius=BAR_RADIUS + 2, fill=SHADOW)
    draw.rounded_rectangle((BAR_LEFT, BAR_TOP, BAR_RIGHT, BAR_BOTTOM), radius=BAR_RADIUS, fill=(36, 12, 20), outline=FROST, width=FRAME)

    # Striped fill, clipped to a rounded shape.
    fill_w = int(inner_w * max(0.0, min(1.0, hp / max_hp)))
    if fill_w > 0 and phase in STRIPES:
        colours = _finale_stripes(hp / max_hp) if finale else STRIPES[phase]
        stripes = _stripes(inner_w, inner_h, colours)
        # Rounded like the well, then cut off where the health ends.
        mask = Image.new("L", (inner_w, inner_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, inner_w - 1, inner_h - 1), radius=inner_h // 2, fill=255)
        ImageDraw.Draw(mask).rectangle((fill_w, 0, inner_w, inner_h), fill=0)
        stripes.putalpha(mask)
        image.alpha_composite(stripes, (inner[0], inner[1]))
        # Glowing snowflake riding the end of the fill.
        tip_x, tip_y = inner[0] + fill_w, (BAR_TOP + BAR_BOTTOM) // 2
        image.alpha_composite(_glow(image.size, (tip_x - 22, tip_y - 22, tip_x + 22, tip_y + 22), (200, 230, 255), 8))
        _snowflake(ImageDraw.Draw(image), tip_x, tip_y, 13, (255, 255, 255), width=3)

    draw = ImageDraw.Draw(image)
    # Snow piled on the frame.
    rng = random.Random(4)
    x = BAR_LEFT + 14
    while x < BAR_RIGHT - 14:
        w = rng.randint(18, 38)
        h = rng.randint(7, 12)
        draw.ellipse((x - w // 2, BAR_TOP - h, x + w // 2, BAR_TOP + h // 2), fill=(240, 246, 255))
        x += rng.randint(14, 30)
    # Icicles under the frame.
    x = BAR_LEFT + 22
    while x < BAR_RIGHT - 22:
        length = rng.randint(6, 16)
        draw.polygon([(x - 4, BAR_BOTTOM - 1), (x + 4, BAR_BOTTOM - 1), (x, BAR_BOTTOM + length)], fill=(206, 226, 248))
        x += rng.randint(18, 34)

    # Weak point marker (not in the finale: the whole bar is below it then).
    weak_x = BAR_LEFT + FRAME + int(inner_w * min(1.0, weak_hp / max_hp))
    if not finale:
        draw.line((weak_x, BAR_TOP - 2, weak_x, BAR_BOTTOM + 2), fill=GOLD, width=3)
        draw.polygon([(weak_x, BAR_TOP - 6), (weak_x - 7, BAR_TOP - 14), (weak_x, BAR_TOP - 22), (weak_x + 7, BAR_TOP - 14)], fill=GOLD, outline=(110, 70, 10))
        draw.text((weak_x + 12, BAR_TOP - 15), "WEAK POINT", font=font("bold", 12), fill=GOLD, anchor="lm", stroke_width=2, stroke_fill=SHADOW)

    # Numbers on the bar.
    draw.text(
        ((BAR_LEFT + BAR_RIGHT) // 2, (BAR_TOP + BAR_BOTTOM) // 2),
        f"{hp:,} / {max_hp:,}",
        font=font("bold", 22),
        fill=(255, 255, 255),
        anchor="mm",
        stroke_width=3,
        stroke_fill=SHADOW,
    )


# ---- team plaques ---------------------------------------------------------


def _fitted(draw: ImageDraw.ImageDraw, text: str, role: str, size: int, max_width: int, minimum: int = 10):
    """Largest font of this role, up to `size`, that keeps `text` within `max_width`."""
    while size > minimum and draw.textlength(text, font=font(role, size)) > max_width:
        size -= 1
    return font(role, size)


def _winner(teams_damage: dict, final_damage: dict) -> str | None:
    ranked = sorted(TEAM_NAMES, key=lambda name: (final_damage.get(name, 0), teams_damage.get(name, 0)), reverse=True)
    first, second = ranked
    key = lambda name: (final_damage.get(name, 0), teams_damage.get(name, 0))  # noqa: E731
    return None if key(first) == key(second) else first


def _plaques(image: Image.Image, phase: str, teams_damage: dict, team_counts: dict, final_damage: dict) -> None:
    finale = phase in ("final",) + ENDED
    scores = {name: (final_damage if finale else teams_damage).get(name, 0) for name in TEAM_NAMES}
    winner = _winner(teams_damage, final_damage) if phase in ENDED else None
    label = "finale damage" if finale else "damage"

    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    boxes = ((BAR_LEFT, 226, 617, 320), (637, 226, BAR_RIGHT, 320))
    for (left, top, right, bottom), name in zip(boxes, TEAM_NAMES):
        style = TEAM_STYLE[name]
        border = GOLD if name == winner else style["colour"]
        draw.rounded_rectangle((left, top, right, bottom), radius=14, fill=(14, 18, 32, 200), outline=border + (255,), width=3 if name == winner else 2)
    image.alpha_composite(layer)

    draw = ImageDraw.Draw(image)
    for (left, top, right, bottom), name in zip(boxes, TEAM_NAMES):
        style = TEAM_STYLE[name]
        icon = _load(style["icon"], (58, 58))
        text_x = left + 16
        if icon is not None:
            image.alpha_composite(icon, (left + 12, top + (bottom - top - 58) // 2))
            text_x = left + 80
        room = right - text_x - 12
        draw.text((text_x, top + 22), name, font=_fitted(draw, name, "festive", 24, room), fill=style["colour"], anchor="lm", stroke_width=2, stroke_fill=SHADOW)
        draw.text((text_x, top + 52), f"{scores[name]:,}", font=font("bold", 28), fill=INK, anchor="lm", stroke_width=2, stroke_fill=SHADOW)
        players = team_counts.get(name, 0)
        detail = f"{label} · {players} player{'s' if players != 1 else ''}"
        draw.text((text_x, top + 80), detail, font=_fitted(draw, detail, "text", 14, room), fill=(190, 198, 214), anchor="lm")
        if name == winner:
            # Gold tag sitting on the plaque's top edge.
            centre = (left + right) // 2
            draw.rounded_rectangle((centre - 46, top - 11, centre + 46, top + 11), radius=10, fill=GOLD, outline=GOLD_DEEP, width=2)
            draw.text((centre, top), "WINNERS", font=font("bold", 13), fill=(60, 30, 6), anchor="mm")

    # Tug-of-war bar between the teams.
    total = sum(scores.values())
    tug_top, tug_bottom = 340, 352
    first, second = TEAM_NAMES
    draw.rounded_rectangle((BAR_LEFT, tug_top, BAR_RIGHT, tug_bottom), radius=6, fill=(30, 30, 44))
    if total:
        split = BAR_LEFT + int((BAR_RIGHT - BAR_LEFT) * scores[first] / total)
        if split > BAR_LEFT:
            draw.rounded_rectangle((BAR_LEFT, tug_top, split, tug_bottom), radius=6, fill=TEAM_STYLE[first]["colour"])
        if split < BAR_RIGHT:
            draw.rounded_rectangle((split, tug_top, BAR_RIGHT, tug_bottom), radius=6, fill=TEAM_STYLE[second]["colour"])
        draw.line((split, tug_top - 4, split, tug_bottom + 4), fill=INK, width=2)
        lead = abs(scores[first] - scores[second])
        if lead == 0:
            caption = "The teams are tied"
        else:
            leader = first if scores[first] > scores[second] else second
            caption = f"{leader} lead by {lead:,}"
    else:
        caption = ("The fight is about to begin!" if phase == "final"
                   else "No damage yet. Open your advent present to strike first.")
    draw.text(((BAR_LEFT + BAR_RIGHT) // 2, 374), caption, font=font("bold", 15), fill=FROST, anchor="mm", stroke_width=2, stroke_fill=SHADOW)


# ---- board ----------------------------------------------------------------


def render_boss(
    hp: int,
    phase: str,
    teams_damage: dict,
    header: str = "Krampus",
    *,
    team_counts: dict | None = None,
    final_damage: dict | None = None,
    max_hp: int = MAX_HP,
    weak_hp: int = VULNERABLE_HP,
) -> bytes:
    """Renders the tracker. `header` is kept for older callers; the ribbon always reads KRAMPUS."""
    image = _backdrop()
    _krampus(image, phase)
    _ribbon(image, phase)
    _health_bar(image, hp, phase, max_hp, weak_hp)
    _plaques(image, phase, teams_damage or {}, team_counts or {}, final_damage or {})
    out = BytesIO()
    image.convert("RGB").save(out, format="PNG")
    return out.getvalue()
