"""Shared rules for the Christmas event: who can play, and how rewards are shown."""

# Where the event can be played. None means every channel. Set a channel id to limit it to one.
PLAY_CHANNEL_ID = None
# Who can play. Empty means everyone. Set role ids to limit it (the booster test used three roles:
# 1403144000092901486, 1473365563932807231, 1404858099268849816).
PLAYER_ROLE_IDS: tuple = ()
# Test mode: nothing is granted and rewards are only logged. False grants real rewards.
TEST_MODE = False
# The event's viewing channel: one Krampus status message (edited hourly), the finale ping and its fight.
STATUS_CHANNEL_ID = 1578994800982630474
# The role pinged when the finale opens. Found by name in the server; set the id to pin it down.
PING_ROLE_NAME = "fablers"
PING_ROLE_ID = None
# Damage each player action adds to Krampus, before the daily cap.
CALENDAR_DAMAGE = 150  # each advent present; the only season damage (tuned so Krampus weakens ~Dec 21)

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
    "gold_fortune": "rewards/crate_fortune.png",
    "gold_divine": "rewards/crate_divine.png",
    "gold_legendary": "rewards/crate_legendary.png",
    "krampus_shard": "krampus/krampus_normal.png",
}

# The finale prize: a Krampus egg. The monster is in monsters.json (level 10, not found in the wild).
KRAMPUS_PET = "Krampus, The Yuletide Terror [Event]"
KRAMPUS_EGG = f"egg:{KRAMPUS_PET}"
# The pet art once it is saved; the boss art until then.
REWARD_ICONS[KRAMPUS_EGG] = "krampus/krampus_pet.png" if (ICON_DIR / "krampus/krampus_pet.png").exists() else "krampus/krampus_normal.png"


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


def can_play(channel_id, member) -> bool:
    if member is None:
        return False
    if PLAY_CHANNEL_ID is not None and channel_id != PLAY_CHANNEL_ID:
        return False
    if not PLAYER_ROLE_IDS:
        return True
    role_ids = {role.id for role in getattr(member, "roles", [])}
    return any(role_id in role_ids for role_id in PLAYER_ROLE_IDS)


def denied_text() -> str:
    where = f" in <#{PLAY_CHANNEL_ID}>" if PLAY_CHANNEL_ID is not None else ""
    if PLAYER_ROLE_IDS:
        return f"The Christmas event is only open to testers{where} for now."
    return f"The Christmas event can only be played{where}." if where else "You can't play the Christmas event here."


def reward_line(kind: str, amount: int) -> str:
    if kind == "snowflakes":
        label = "snowflakes"
    elif kind == "pet_xp_potion":
        label = f"Pet XP Potion{'s' if amount != 1 else ''}"
    elif kind.startswith("crate:"):
        base = REWARD_NAMES.get(kind, kind.split(":", 1)[1].title() + " crate")
        label = base if amount == 1 else base + "s"
    elif kind.startswith("egg:"):
        label = kind.split(":", 1)[1] + (" egg" if amount == 1 else " eggs")
    else:
        label = kind.replace("_", " ")
    return f"{amount} {label}"


# ---- who may act ------------------------------------------------------------
# `$alt <command>` runs a command as the linked alt: ctx.author is the alt and ctx.alt_invoker_id
# is the main who typed it. Discord buttons, though, are pressed by the main. So every personal
# board remembers its owner (the account it acts for) and who may press it: the owner and, when
# opened through `$alt`, the main who opened it. Nobody else can act on someone else's board.


def acting_ids(ctx) -> frozenset:
    """Accounts allowed to press a board opened by this command: its author, plus the main behind `$alt`."""
    allowed = {ctx.author.id}
    invoker = getattr(ctx, "alt_invoker_id", None)
    if invoker is not None:
        allowed.add(int(invoker))
    return frozenset(allowed)


def ctx_can_play(ctx) -> bool:
    """The event gate for a command. Through `$alt`, a tester main may play their linked alt."""
    channel_id = ctx.channel.id if ctx.channel else None
    if can_play(channel_id, ctx.author):
        return True
    invoker = getattr(ctx, "alt_invoker_id", None)
    if invoker is not None and ctx.guild is not None:
        return can_play(channel_id, ctx.guild.get_member(int(invoker)))
    return False


def owner_check(interaction, allowed: frozenset, what: str, command: str):
    """None if this person may press the board, else the message to show them."""
    if PLAY_CHANNEL_ID is not None and interaction.channel_id != PLAY_CHANNEL_ID:
        return denied_text()
    if interaction.user.id not in allowed:
        return f"This {what} belongs to someone else. Open your own with `{command}`."
    return None
