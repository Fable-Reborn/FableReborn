"""Advent calendar rules. No Discord imports, so it can be tested on its own."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from ..common import TEST_MODE  # noqa: F401  (re-exported for the cog)

DAY_COUNT = 25
EVENT_YEAR = 2026
# Day N unlocks at 00:00 UTC on December N. Same moment for every player.
# The December day the calendar goes live. Days before it are missed for everyone and cannot be opened.
# Catch-up covers only the days from launch to today.
LAUNCH_DAY = 1  # every day from Dec 1 can be opened; a player's first open hands out all they missed
# True: a player who was away can claim every unlocked day they missed since launch (each once).
# False: each day can only be claimed on its own day.
CATCH_UP = True


class CalendarError(Exception):
    pass


@dataclass(frozen=True)
class Option:
    label: str
    rewards: tuple  # ((kind, amount), ...). kind is "snowflakes", "pet_xp_potion" or "crate:<rarity>".


def _one(label: str, *rewards) -> tuple:
    return (Option(label, tuple(rewards)),)


def _choice(first: Option, second: Option) -> tuple:
    return (first, second)


# Same gifts for everyone. Days with two options are a pick: the player chooses one.
DAYS: dict[int, tuple] = {
    1: _one("Snowflake handful", ("snowflakes", 100)),
    2: _one("Pet XP potion", ("pet_xp_potion", 1)),
    3: _one("Common crate", ("crate:common", 1)),
    4: _one("Snowflake handful", ("snowflakes", 150)),
    5: _one("Pet XP potion", ("pet_xp_potion", 1)),
    6: _one("Uncommon crate", ("crate:uncommon", 1)),
    7: _choice(
        Option("Legendary crate", (("crate:legendary", 1),)),
        Option("Pet XP potion and 150 snowflakes", (("pet_xp_potion", 1), ("snowflakes", 150))),
    ),
    8: _one("Snowflake sack", ("snowflakes", 200)),
    9: _one("Pet XP potion", ("pet_xp_potion", 1)),
    10: _one("Legendary crate", ("crate:legendary", 1)),
    11: _one("Snowflake sack", ("snowflakes", 250)),
    12: _one("Pet XP potion", ("pet_xp_potion", 1)),
    13: _one("Magic crate", ("crate:magic", 1)),
    14: _choice(
        Option("Legendary crate", (("crate:legendary", 1),)),
        Option("Fortune crate", (("crate:fortune", 1),)),
    ),
    15: _one("Snowflake sack", ("snowflakes", 300)),
    16: _one("Pet XP potion", ("pet_xp_potion", 1)),
    17: _one("Two Legendary crates", ("crate:legendary", 2)),
    18: _one("Snowflake sack", ("snowflakes", 350)),
    19: _one("Pet XP potion", ("pet_xp_potion", 1)),
    20: _choice(
        Option("Two Legendary crates", (("crate:legendary", 2),)),
        Option("Fortune crate", (("crate:fortune", 1),)),
    ),
    21: _one("Snowflake sack", ("snowflakes", 400)),
    22: _one("Pet XP potion", ("pet_xp_potion", 1)),
    23: _one("Two Magic crates", ("crate:magic", 2)),
    24: _choice(
        Option("Legendary crate", (("crate:legendary", 1),)),
        Option("Two Fortune crates", (("crate:fortune", 2),)),
    ),
    25: _choice(
        Option("Two Legendary crates", (("crate:legendary", 2),)),
        Option("Divine crate", (("crate:divine", 1),)),
    ),
}


def current_day(now: datetime) -> int:
    """Calendar day for a UTC time: 0 before December, 1-25 in December, 25 after."""
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    start = date(EVENT_YEAR, 12, 1)
    return max(0, min((now_utc.date() - start).days + 1, DAY_COUNT))


def seconds_until_next_unlock(now: datetime) -> int:
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    tomorrow = datetime.combine(now_utc.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return int((tomorrow - now_utc).total_seconds())


def unlocked_days(today: int) -> range:
    """Days that have been live at some point: launch day up to today."""
    return range(max(1, LAUNCH_DAY), today + 1)


def eligible_days() -> range:
    """Every day a player can ever open. All of these earn the full-calendar bonus."""
    return range(max(1, LAUNCH_DAY), DAY_COUNT + 1)


def claimable_days(today: int, claimed: set) -> list:
    """Days this player can open right now, earliest first."""
    if CATCH_UP:
        candidates = unlocked_days(today)
    else:
        candidates = range(today, today + 1) if today >= max(1, LAUNCH_DAY) else range(0)
    return [day for day in candidates if day not in claimed]


def day_state(day: int, today: int, claimed: set) -> str:
    """claimed, ready (can be opened now), missed (closed before launch, or passed with catch-up off) or locked."""
    if day in claimed:
        return "claimed"
    if day < LAUNCH_DAY:
        return "missed"
    if day > today:
        return "locked"
    if CATCH_UP or day == today:
        return "ready"
    return "missed"


def claim(claims: dict, user_id: int, day: int, today: int, choice: int = 0) -> tuple:
    """Records a claim and returns the rewards. `claims` maps user_id -> {day: choice index}."""
    if day not in DAYS:
        raise CalendarError("That day is not on the calendar.")
    user_claims = claims.setdefault(user_id, {})
    if day in user_claims:
        raise CalendarError(f"You already opened day {day}.")
    if day not in claimable_days(today, set(user_claims)):
        raise CalendarError(f"Day {day} is not open yet.")
    options = DAYS[day]
    if not 0 <= choice < len(options):
        raise CalendarError("Pick one of the options on that day.")
    user_claims[day] = choice
    return options[choice].rewards


# Given once, to players who open every day from launch to day 25.
COMPLETION_BONUS = Option("Advent Keeper bonus", (("crate:legendary", 1), ("snowflakes", 500)))


def is_complete(claimed: set) -> bool:
    return all(day in claimed for day in eligible_days())


def bonus_due(claimed: set, already_given: bool) -> bool:
    """True the first time a player has opened every eligible day."""
    return not already_given and is_complete(claimed)


def reset_user(claims: dict, user_id: int) -> None:
    claims.pop(user_id, None)
