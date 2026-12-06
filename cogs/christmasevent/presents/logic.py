"""Christmas present grid rules. No Discord imports, so it can be tested on its own."""

from dataclasses import dataclass, field

GRID_SIZE = 5
PRESENT_COUNT = GRID_SIZE * GRID_SIZE
COOLDOWN_SECONDS = 3600
GOLD_CHANCE = 0.10
# Snowflakes in a red snowflake present.
PRESENT_SNOWFLAKES = 100
# A player who opens this many red presents in a row gets a guaranteed gold reveal next.
PITY_AFTER_RED = 10

# (kind, title, text, weight). `kind` picks the opened-box art on the shelf and the reward icon.
RED_REWARDS = (
    ("coal", "A lump of coal", "Naughty list, but it is warm. Nothing else inside.", 20),
    ("snowflakes", "100 snowflakes", "A pile of snowflakes, still cold.", 45),
    ("ornament", "A glass ornament", "A keepsake for the shelf. It catches the light.", 25),
    ("crate", "A festive crate", "Tied with red ribbon. Open it from your inventory.", 10),
)
# Half of golden presents hold a shard, half a top crate: Fortune, Divine or Legendary, a third each.
GOLD_REWARDS = (
    ("gold_fortune", "A golden Fortune crate", "It hums. Worth more than the rest of the grid.", 1),
    ("gold_divine", "A golden Divine crate", "It glows from the inside. A rare find.", 1),
    ("gold_legendary", "A golden Legendary crate", "Heavy, and warm to the touch.", 1),
    ("krampus_shard", "A Krampus shard", "Each shard adds 20% to your strikes in the Krampus finale, up to 60%.", 3),
)
GOLD_CRATES = ("gold_fortune", "gold_divine", "gold_legendary")


@dataclass(frozen=True)
class Reveal:
    kind: str
    golden: bool
    title: str
    text: str


@dataclass
class PresentRound:
    # index -> (user_id, Reveal)
    opened: dict = field(default_factory=dict)
    # user_id -> number of red reveals in a row (this round)
    red_streak: dict = field(default_factory=dict)

    def is_full(self) -> bool:
        return len(self.opened) >= PRESENT_COUNT


def roll_reveal(rng, force_gold: bool = False) -> Reveal:
    golden = force_gold or rng.random() < GOLD_CHANCE
    table = GOLD_REWARDS if golden else RED_REWARDS
    kind, title, text, _weight = rng.choices(table, weights=[row[3] for row in table])[0]
    return Reveal(kind=kind, golden=golden, title=title, text=text)


def open_error(round_: PresentRound, index: int, user_id: int, last_open: dict, now: float) -> str | None:
    if not 0 <= index < PRESENT_COUNT:
        return "That present is not on the grid."
    if index in round_.opened:
        return "Someone already opened that one. Pick another."
    previous = last_open.get(user_id)
    if previous is not None and now - previous < COOLDOWN_SECONDS:
        minutes = max(1, int((COOLDOWN_SECONDS - (now - previous)) // 60) + 1)
        return f"Your sleigh needs a rest. You can open another present in about {minutes} min."
    return None


def apply_open(round_: PresentRound, index: int, user_id: int, last_open: dict, now: float, rng) -> Reveal:
    """Caller must check open_error() first. Records the open and returns what was inside."""
    force_gold = round_.red_streak.get(user_id, 0) >= PITY_AFTER_RED
    reveal = roll_reveal(rng, force_gold=force_gold)
    round_.opened[index] = (user_id, reveal)
    round_.red_streak[user_id] = 0 if reveal.golden else round_.red_streak.get(user_id, 0) + 1
    last_open[user_id] = now
    return reveal
