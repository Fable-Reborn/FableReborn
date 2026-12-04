"""Shared rules for the Christmas event: who can play, and how rewards are shown."""

# Channel where the event is played while it is in testing.
PLAY_CHANNEL_ID = 1476899636429197412
# Only members with one of these roles can play, while testing.
PLAYER_ROLE_IDS = (1403144000092901486, 1473365563932807231, 1404858099268849816)
# Test mode: nothing is granted. Rewards are logged instead.
TEST_MODE = True
# Damage each player action adds to Krampus, before the daily cap.
PRESENT_DAMAGE = 25
CALENDAR_DAMAGE = 40

from pathlib import Path

ICON_DIR = Path(__file__).resolve().parents[2] / "assets" / "christmas"

# Reward kind -> icon file under assets/christmas. Used as the embed thumbnail.
REWARD_ICONS = {
    "snowflakes": "rewards/snowflake.png",
    "pet_xp_potion": "rewards/pet_xp_potion.png",
    "crate:common": "rewards/crate_common.png",
    "crate:uncommon": "rewards/crate_uncommon.png",
    "crate:rare": "rewards/crate_rare.png",
    "crate:magic": "rewards/crate_magic.png",
    "crate:legendary": "rewards/crate_legendary.png",
    "crate:divine": "rewards/crate_divine.png",
    "crate:fortune": "rewards/crate_fortune.png",
    "crate": "presents/open_crate.png",
    "coal": "presents/open_coal.png",
    "ornament": "presents/open_ornament.png",
    "gold_crate": "rewards/crate_legendary.png",
    "krampus_shard": "krampus/krampus_normal.png",
}


REWARD_NAMES = {
    "crate:common": "Common crate",
    "crate:uncommon": "Uncommon crate",
    "crate:rare": "Rare crate",
    "crate:magic": "Magic crate",
    "crate:legendary": "Legendary crate",
    "crate:divine": "Divine crate",
    "crate:materials": "Materials crate",
    "crate:fortune": "Fortune crate",
}


def icon_file(kind: str):
    """Returns (path, filename) for a reward icon, or None if there is no icon."""
    relative = REWARD_ICONS.get(kind)
    if relative is None:
        return None
    path = ICON_DIR / relative
    return (path, path.name) if path.exists() else None


def can_play(channel_id: int, member) -> bool:
    if channel_id != PLAY_CHANNEL_ID or member is None:
        return False
    role_ids = {role.id for role in getattr(member, "roles", [])}
    return any(role_id in role_ids for role_id in PLAYER_ROLE_IDS)


def denied_text() -> str:
    return f"The Christmas event is only open to testers in <#{PLAY_CHANNEL_ID}> for now."


def reward_line(kind: str, amount: int) -> str:
    if kind == "snowflakes":
        label = "snowflakes"
    elif kind == "pet_xp_potion":
        label = f"Pet XP Potion{'s' if amount != 1 else ''}"
    elif kind.startswith("crate:"):
        base = REWARD_NAMES.get(kind, kind.split(":", 1)[1].title() + " crate")
        label = base if amount == 1 else base + "s"
    else:
        label = kind.replace("_", " ")
    return f"{amount} {label}"
