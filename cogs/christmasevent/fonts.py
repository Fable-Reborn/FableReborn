"""Fonts for the Christmas boards.

Two holiday fonts ship in assets/christmas/fonts (Mountains of Christmas, Apache 2.0; Grenze Gotisch, OFL).
The rest are fonts the bot already ships. A missing holiday font falls back to Cinzel, then Pillow's default.
"""

from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

ASSETS = Path(__file__).resolve().parents[2] / "assets"
THEME_FONTS = ASSETS / "profile_themes" / "fonts"
HOLIDAY_FONTS = ASSETS / "christmas" / "fonts"

# role -> (file, variable-font weight or None)
FILES = {
    "festive": (HOLIDAY_FONTS / "MountainsofChristmas-Bold.ttf", None),  # shelf and calendar headers
    "krampus": (HOLIDAY_FONTS / "GrenzeGotisch.ttf", 800),  # blackletter for the Krampus banner
    "title": (THEME_FONTS / "Cinzel.ttf", None),  # carved serif for other headings
    "bold": (THEME_FONTS / "Lato-Bold.ttf", None),  # numbers and labels
    "text": (THEME_FONTS / "Lato-Regular.ttf", None),
}
FALLBACK = {"festive": "title", "krampus": "title", "title": "text"}


def _load(role: str, size: int):
    path, weight = FILES.get(role, FILES["text"])
    loaded = ImageFont.truetype(str(path), size)
    if weight is not None:
        try:
            loaded.set_variation_by_axes([weight])
        except (OSError, AttributeError):
            pass  # Pillow built without variable-font support: keep the default weight.
    return loaded


@lru_cache(maxsize=64)
def font(role: str, size: int):
    while True:
        try:
            return _load(role, size)
        except OSError:
            role = FALLBACK.get(role)
            if role is None:
                break
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()
