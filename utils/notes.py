"""Player notes: the rules for `$notes`, a private notebook each player keeps in the bot.

A note has a title (unique per player, case ignored) and details. Notes belong to the account
that runs the command, so through `$alt` they are the alt's. Nobody can read or change another
player's notes: every query is scoped to the owner's id.

Discord-free so the cog and the tests can share it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# ---- limits ------------------------------------------------------------------------------------
MAX_NOTES = 50          # notes per player
MAX_TITLE = 80          # characters in a title
MAX_DETAILS = 1500      # characters in a note's details (well under an embed's 4096)
PAGE_SIZE = 8           # notes per page of the list
PREVIEW = 70            # characters of details shown per note in the list
SNIPPET = 90            # characters of details shown around a search match

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS player_notes (
    id          bigserial PRIMARY KEY,
    user_id     bigint NOT NULL,
    title       text NOT NULL,
    details     text NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS player_notes_owner_title ON player_notes (user_id, lower(title));
"""

# Serialises one player's writes, so two quick `$notes add` can't slip past MAX_NOTES together.
LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext('player_notes'), hashtext($1::text))"


class NoteProblem(Exception):
    """Input the notebook refuses. args[0] is a short code, args[1] the message for the player."""

    @property
    def code(self) -> str:
        return self.args[0]

    @property
    def message(self) -> str:
        return self.args[1]


@dataclass(frozen=True)
class Note:
    id: int
    title: str
    details: str

    @classmethod
    def from_row(cls, row) -> "Note":
        return cls(int(row["id"]), row["title"], row["details"] or "")


# ---- cleaning input ----------------------------------------------------------------------------
_SPACES = re.compile(r"\s+")
_MENTION = re.compile(r"@(everyone|here)", re.IGNORECASE)


def clean_title(raw) -> str:
    """A title on one line: whitespace collapsed, `|` refused (it splits title from details)."""
    title = _SPACES.sub(" ", str(raw or "")).strip()
    if not title:
        raise NoteProblem("empty_title", "Give the note a title.")
    if "|" in title:
        raise NoteProblem("bar_title", "A title can't contain `|`: it separates the title from the details.")
    if len(title) > MAX_TITLE:
        raise NoteProblem("long_title", f"Titles can be at most {MAX_TITLE} characters (yours is {len(title)}).")
    return title


def clean_details(raw, *, allow_empty: bool = True) -> str:
    """Details keep their line breaks; trailing spaces and runs of blank lines are trimmed."""
    lines = [line.rstrip() for line in str(raw or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    details = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not details and not allow_empty:
        raise NoteProblem("empty_details", "Write something for the details.")
    if len(details) > MAX_DETAILS:
        raise NoteProblem("long_details", f"Details can be at most {MAX_DETAILS} characters (yours is {len(details)}).")
    return details


def split_input(text, *, need_details: bool = False) -> tuple[str, str]:
    """`Title | details` -> (title, details). The first `|` splits; later ones belong to the details."""
    text = str(text or "")
    if not text.strip():
        raise NoteProblem("empty", "Nothing to save: write `Title | details`.")
    title, bar, details = text.partition("|")
    if need_details and not bar:
        raise NoteProblem("no_bar", "Put a `|` between the title and the new text: `Title | text`.")
    return clean_title(title), clean_details(details, allow_empty=not need_details)


def check_room(count: int) -> None:
    if count >= MAX_NOTES:
        raise NoteProblem("full", f"Your notebook is full ({MAX_NOTES} notes). Delete one first.")


def joined_details(old: str, extra: str) -> str:
    """Details with `extra` added on a new line, refused if the result is too long."""
    combined = f"{old}\n{extra}" if old else extra
    if len(combined) > MAX_DETAILS:
        raise NoteProblem("long_details", f"That would make the details {len(combined)} characters; the most is {MAX_DETAILS}.")
    return combined


# ---- finding a note ----------------------------------------------------------------------------

def find(notes, query) -> Note | None:
    """The note a player means by `query`: its title (case ignored), else its number (`12` or `#12`)."""
    wanted = _SPACES.sub(" ", str(query or "")).strip()
    if not wanted:
        return None
    lowered = wanted.casefold()
    for note in notes:
        if note.title.casefold() == lowered:
            return note
    number = wanted[1:] if wanted.startswith("#") else wanted
    if number.isdigit():
        for note in notes:
            if note.id == int(number):
                return note
    return None


def search(notes, query) -> list[Note]:
    """Notes whose title or details contain every word of `query` (case ignored), title hits first."""
    words = [w.casefold() for w in _SPACES.split(str(query or "").strip()) if w]
    if not words:
        return []
    hits = [n for n in notes if all(w in f"{n.title}\n{n.details}".casefold() for w in words)]
    return sorted(hits, key=lambda n: not any(w in n.title.casefold() for w in words))


# ---- showing notes -----------------------------------------------------------------------------

def one_line(text) -> str:
    return _SPACES.sub(" ", str(text or "")).strip()


def truncate(text, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def snippet(details, query, width: int = SNIPPET) -> str:
    """A one-line piece of `details` around the first word of `query` it contains."""
    flat = one_line(details)
    if len(flat) <= width:
        return flat
    words = [w.casefold() for w in _SPACES.split(str(query or "").strip()) if w]
    at = min((flat.casefold().find(w) for w in words if w in flat.casefold()), default=0)
    start = max(0, min(at - width // 3, len(flat) - width))
    piece = flat[start: start + width].strip()
    return ("…" if start > 0 else "") + piece + ("…" if start + width < len(flat) else "")


def safe(text) -> str:
    """Text a note puts in a message, with @everyone/@here defused (pings are off as well)."""
    return _MENTION.sub("@​\\1", str(text or ""))


def list_line(note: Note, detail: str | None = None) -> str:
    """One entry of a list: number and title, then a short line of the details (or `detail`)."""
    detail = truncate(one_line(note.details), PREVIEW) if detail is None else detail
    head = f"`#{note.id}` **{safe(truncate(one_line(note.title), MAX_TITLE))}**"
    return f"{head}\n {safe(detail)}" if detail else head


def page_count(total: int, size: int = PAGE_SIZE) -> int:
    return max(1, -(-total // size))


def page(items, number: int, size: int = PAGE_SIZE) -> tuple[list, int]:
    """The items on page `number` (clamped into range) and the page actually shown."""
    number = min(max(0, number), page_count(len(items), size) - 1)
    return list(items[number * size:(number + 1) * size]), number
