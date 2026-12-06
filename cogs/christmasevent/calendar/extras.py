"""The surprise inside each advent present, on top of the day's gift. No Discord imports.

Every present opened (one a day) rolls once: sometimes it is golden, holding a top crate or a
Krampus shard; sometimes a lump of coal comes with the gift, for the shop's coal exchange.
"""

from dataclasses import dataclass

GOLD_CHANCE = 0.10
COAL_CHANCE = 0.35
# Inside a golden present: a shard half the time, else a Fortune, Divine or Legendary crate (a third each).
GOLD_WEIGHTS = {"gold_fortune": 1, "gold_divine": 1, "gold_legendary": 1, "krampus_shard": 3}


@dataclass(frozen=True)
class Extra:
    kind: str
    golden: bool
    rewards: tuple  # real grants, like a calendar option's
    text: str


EXTRAS = {
    "gold_fortune": Extra("gold_fortune", True, (("crate:fortune", 1),), "✨ **Golden present!** A **Fortune crate** was tucked inside."),
    "gold_divine": Extra("gold_divine", True, (("crate:divine", 1),), "✨ **Golden present!** A **Divine crate** was tucked inside."),
    "gold_legendary": Extra("gold_legendary", True, (("crate:legendary", 1),), "✨ **Golden present!** A **Legendary crate** was tucked inside."),
    "krampus_shard": Extra(
        "krampus_shard", True, (),
        "✨ **Golden present!** A **Krampus shard** was tucked inside: +20% to your finale strikes (up to 60%).",
    ),
    "coal": Extra("coal", False, (), "🪨 A lump of **coal** came with it. Trade coal in the shop (`$cs`)."),
}


def roll_extra(rng) -> str | None:
    """The surprise for one present: an EXTRAS key, or None for just the gift."""
    roll = rng.random()
    if roll < GOLD_CHANCE:
        kinds = list(GOLD_WEIGHTS)
        return rng.choices(kinds, weights=[GOLD_WEIGHTS[kind] for kind in kinds])[0]
    if roll < GOLD_CHANCE + COAL_CHANCE:
        return "coal"
    return None


def is_golden(extra: str | None) -> bool:
    return extra in EXTRAS and EXTRAS[extra].golden
