"""Elf Hunt rules. No Discord or database imports, so it can be tested on its own.

Each player has their own 5x5 board of presents hiding ELVES elves, and on some boards Santa.
One pick opens one present. An empty present shows how many elves are in the 8 presents around it.
The board stays until all its elves are found; then a fresh one is dealt.

Picks come one every PICK_MINUTES and save up to BANK_MAX, with at most DAILY_PICKS a UTC day.
Numbers were set by simulation: a player who plays every day earns about 2,000 snowflakes over the
season picking at random, and about 4,000 using the hints. Santa turns up for about 1 player in 4.
"""

from dataclasses import dataclass, field

SIZE = 5
CELLS = SIZE * SIZE
ELVES = 3
SANTA_CHANCE = 0.04  # share of boards with Santa hiding in a non-elf present

PICK_MINUTES = 10
BANK_MAX = 6
DAILY_PICKS = 18

EMPTY_SNOWFLAKES = (1, 3)
ELF_SNOWFLAKES = 15
CLEAR_SNOWFLAKES = 40
SANTA_REWARDS = (("crate:legendary", 1), ("snowflakes", 150))

ELF, SANTA = "elf", "santa"  # opened cells hold one of these, or the hint number as text


class HuntError(Exception):
    pass


def neighbours(cell: int) -> list:
    row, col = divmod(cell, SIZE)
    return [
        r * SIZE + c
        for r in range(row - 1, row + 2)
        for c in range(col - 1, col + 2)
        if (r, c) != (row, col) and 0 <= r < SIZE and 0 <= c < SIZE
    ]


@dataclass
class Board:
    elves: list
    santa: int | None
    opened: dict = field(default_factory=dict)  # cell -> ELF, SANTA or the hint ("0".."8")

    def found(self) -> int:
        return sum(1 for value in self.opened.values() if value == ELF)


def new_board(rng) -> Board:
    elves = rng.sample(range(CELLS), ELVES)
    santa = None
    if rng.random() < SANTA_CHANCE:
        santa = rng.choice([cell for cell in range(CELLS) if cell not in elves])
    return Board(sorted(elves), santa)


@dataclass
class Hunter:
    board: Board
    bank: int = BANK_MAX
    bank_at: float = 0.0  # when the next saved pick started charging
    day: int = 0  # UTC day ordinal that picks_today counts
    picks_today: int = 0
    elves: int = 0
    cleared: int = 0
    santas: int = 0
    snowflakes: int = 0


def new_hunter(rng, now: float) -> Hunter:
    return Hunter(new_board(rng), bank=BANK_MAX, bank_at=now)


def _charge(hunter: Hunter, now: float) -> None:
    """Adds the picks that charged since bank_at."""
    step = PICK_MINUTES * 60
    if hunter.bank >= BANK_MAX:
        hunter.bank, hunter.bank_at = BANK_MAX, now
        return
    gained = int(max(0.0, now - hunter.bank_at) // step)
    if gained:
        hunter.bank = min(BANK_MAX, hunter.bank + gained)
        hunter.bank_at = now if hunter.bank >= BANK_MAX else hunter.bank_at + gained * step


def _new_day(hunter: Hunter, day: int) -> None:
    if hunter.day != day:
        hunter.day, hunter.picks_today = day, 0


def status(hunter: Hunter, now: float, day: int) -> dict:
    """Picks ready now, seconds to the next one, and picks left today. Changes nothing lasting."""
    probe = Hunter(hunter.board, hunter.bank, hunter.bank_at, hunter.day, hunter.picks_today)
    _charge(probe, now)
    _new_day(probe, day)
    left_today = max(0, DAILY_PICKS - probe.picks_today)
    ready = min(probe.bank, left_today)
    wait = 0 if probe.bank >= BANK_MAX else int(probe.bank_at + PICK_MINUTES * 60 - now) + 1
    return {"ready": ready, "bank": probe.bank, "next_in": max(0, wait), "left_today": left_today,
            "picks_today": probe.picks_today}


def pick(hunter: Hunter, cell: int, now: float, day: int, rng) -> dict:
    """Opens one present. Returns what happened: kind (ELF, SANTA or "empty"), hint, rewards,
    cleared (the board was finished and a fresh one dealt). Raises HuntError and changes nothing
    if the pick isn't allowed."""
    if not 0 <= cell < CELLS:
        raise HuntError("That present isn't on the board.")
    if cell in hunter.board.opened:
        raise HuntError("That present is already open. Pick another.")
    _new_day(hunter, day)
    if hunter.picks_today >= DAILY_PICKS:
        raise HuntError(f"You've used all {DAILY_PICKS} picks for today. Fresh picks at 00:00 UTC.")
    _charge(hunter, now)
    if hunter.bank < 1:
        wait = int(hunter.bank_at + PICK_MINUTES * 60 - now) + 1
        minutes, seconds = divmod(max(1, wait), 60)
        raise HuntError(f"Your next pick is ready in {minutes}m {seconds:02d}s.")
    if hunter.bank >= BANK_MAX:
        hunter.bank_at = now  # the timer for the next pick starts when a full bank is first used
    hunter.bank -= 1
    hunter.picks_today += 1

    board = hunter.board
    result = {"kind": "empty", "hint": None, "rewards": [], "cleared": False, "cell": cell}
    if cell in board.elves:
        board.opened[cell] = ELF
        hunter.elves += 1
        result["kind"] = ELF
        result["rewards"].append(("snowflakes", ELF_SNOWFLAKES))
        if board.found() >= ELVES:
            result["rewards"].append(("snowflakes", CLEAR_SNOWFLAKES))
            result["cleared"] = True
            hunter.cleared += 1
            hunter.board = new_board(rng)
    elif cell == board.santa:
        board.opened[cell] = SANTA
        hunter.santas += 1
        result["kind"] = SANTA
        result["rewards"].extend(SANTA_REWARDS)
    else:
        hint = sum(1 for other in neighbours(cell) if other in board.elves)
        board.opened[cell] = str(hint)
        result["hint"] = hint
        result["rewards"].append(("snowflakes", rng.randint(*EMPTY_SNOWFLAKES)))
    hunter.snowflakes += sum(amount for kind, amount in result["rewards"] if kind == "snowflakes")
    return result


# ---- end-of-hunt prizes ---------------------------------------------------------

PRIZE_PLACES = 10
# (first place, last place, snowflakes, choices). Each choice is (key, label, crates); the player
# picks one choice and gets it plus the snowflakes.
PRIZE_TIERS = (
    (1, 1, 3000, (("divine", "3 Divine crates", (("crate:divine", 3),)),
                  ("fortune", "3 Fortune crates", (("crate:fortune", 3),)),
                  ("legendary", "6 Legendary crates", (("crate:legendary", 6),)))),
    (2, 2, 2000, (("divine", "2 Divine crates", (("crate:divine", 2),)),
                  ("fortune", "2 Fortune crates", (("crate:fortune", 2),)),
                  ("legendary", "4 Legendary crates", (("crate:legendary", 4),)))),
    (3, 3, 1500, (("divine", "1 Divine crate", (("crate:divine", 1),)),
                  ("fortune", "1 Fortune crate", (("crate:fortune", 1),)),
                  ("legendary", "3 Legendary crates", (("crate:legendary", 3),)))),
    (4, 10, 500, (("legendary", "1 Legendary crate", (("crate:legendary", 1),)),
                  ("fortune", "1 Fortune crate", (("crate:fortune", 1),)),
                  ("magic", "4 Magic crates", (("crate:magic", 4),)))),
)


def ranking(hunters: dict) -> list:
    """[(user_id, hunter), ...] best first: most elves, then most boards cleared, then most Santas.
    Players with no elves aren't ranked. A full tie goes to the lower user id, so it never changes."""
    ranked = [(uid, h) for uid, h in hunters.items() if h.elves > 0]
    ranked.sort(key=lambda pair: (-pair[1].elves, -pair[1].cleared, -pair[1].santas, pair[0]))
    return ranked


def prize_tier(place: int):
    """(snowflakes, choices) for a place, or None outside the prize places."""
    for first, last, snowflakes, choices in PRIZE_TIERS:
        if first <= place <= last:
            return snowflakes, choices
    return None


def prize_rewards(place: int, choice: str):
    """The full reward list for a place and a choice key. Raises HuntError for a bad pick."""
    tier = prize_tier(place)
    if tier is None:
        raise HuntError("Only the top 10 get a prize.")
    snowflakes, choices = tier
    for key, label, crates in choices:
        if key == choice:
            return label, [("snowflakes", snowflakes), *crates]
    raise HuntError("That isn't one of the choices.")


# ---- saving -----------------------------------------------------------------


def to_dict(hunter: Hunter) -> dict:
    board = hunter.board
    return {
        "board": {"elves": board.elves, "santa": board.santa, "opened": {str(k): v for k, v in board.opened.items()}},
        "bank": hunter.bank, "bank_at": hunter.bank_at, "day": hunter.day, "picks_today": hunter.picks_today,
        "elves": hunter.elves, "cleared": hunter.cleared, "santas": hunter.santas, "snowflakes": hunter.snowflakes,
    }


def from_dict(data: dict) -> Hunter:
    raw = data["board"]
    board = Board([int(c) for c in raw["elves"]], None if raw.get("santa") is None else int(raw["santa"]),
                  {int(k): v for k, v in raw.get("opened", {}).items()})
    return Hunter(board, int(data.get("bank", BANK_MAX)), float(data.get("bank_at", 0.0)), int(data.get("day", 0)),
                  int(data.get("picks_today", 0)), int(data.get("elves", 0)), int(data.get("cleared", 0)),
                  int(data.get("santas", 0)), int(data.get("snowflakes", 0)))
