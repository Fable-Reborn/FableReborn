"""Which cogs load when the bot boots: the `initial_extensions` list in config.toml.

Reads the list (a cog commented out, `#"cogs.vote",`, counts as switched off) and writes it
back with only that block changed, so the rest of config.toml (tokens, settings, comments) is
left exactly as it was. Switched-off cogs stay in the list as comments, so they're easy to see
and switch back on. Changes take effect at the next boot.

Discord-free so the command and tests can share it.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import tomli

# Always switched on: the cogs that hold the GM tools (this command included), so a bad save
# can't lock staff out.
PROTECTED = frozenset({"cogs.game_master", "cogs.reload", "cogs.owner"})
# Extra cogs loaded at boot whatever config.toml says, for when config.toml can't be edited: add a cog
# here and it loads at the next boot. One config.toml already lists is left alone, never loaded twice.
EXTRA_COGS = (
    "cogs.fables",       # the Fables (web games) and the Tiamat unlock
    "cogs.aiplayer",
    "cogs.elixirs",      # battle elixirs brewed in the Fables Library
    "cogs.petart",       # readers asking for their pets to be drawn walking in the Library
    "cogs.tiamat",       # $link, $rpg, $tdragon
    "cogs.companions",   # Tiamat companions, reward DMs and the Clutch badge
    "cogs.rebuild",      # rebuilding Draslin after The Tiamat Sacrament
    "cogs.statcalc",     # slider calculator for raid attack, defense, and health
    "cogs.wish",         # birthday wishes: $wish, staff approval, $wish redeem, the card
    "cogs.getwell",      # get well wishes: $getwell, staff approval, $getwell redeem, the card ($gmgetwell)
    "cogs.equipment",    # armory. Stays closed until a GM runs `$gear switch on`
    "cogs.supporterboard",  # Hall of Supporters: $supporters setup #channel, refreshed hourly
    "cogs.gm_events",    # GM silent (sealed-bid) auctions and raffles: $gmsilent, $gmraffle, $raffle buy
    "cogs.notes",        # players' private notebooks: $notes create/add/view/edit/append/rename/delete/search
    "cogs.ready",        # $ready / $rdy: what a player can do right now
    "cogs.christmasevent",  # Christmas test: $calendar, $presents, $krampus. Boosters channel and tester roles only
)
# Quest campaigns, faction-aware conversations and shops share the Factions service, so it loads
# ahead of Quests even on older configs.
FACTIONS, QUESTS = "cogs.factions", "cogs.quests"
ALWAYS_LOADED = frozenset({*EXTRA_COGS, FACTIONS})


def with_extras(extensions) -> list[str]:
    """config.toml's cogs plus every always-loaded cog it doesn't list, Factions just before Quests."""
    extensions = list(extensions)
    if FACTIONS not in extensions:
        extensions.insert(extensions.index(QUESTS) if QUESTS in extensions else len(extensions), FACTIONS)
    extensions += [name for name in EXTRA_COGS if name not in extensions]
    return extensions

_START = re.compile(r"^\s*initial_extensions\s*=\s*\[")
_ENTRY = re.compile(r'^\s*(#)?\s*"([^"]+)"\s*,?\s*(?:#.*)?$')


@dataclass
class Entry:
    name: str
    enabled: bool


def _block(lines: list[str]) -> tuple[int, int]:
    """The line numbers of `initial_extensions = [` and its closing `]`."""
    for start, line in enumerate(lines):
        if _START.match(line):
            if "]" in line.split("[", 1)[1]:
                raise ValueError("initial_extensions must be written one cog per line")
            for end in range(start + 1, len(lines)):
                if lines[end].strip().startswith("]"):
                    return start, end
            raise ValueError("initial_extensions has no closing ]")
    raise ValueError("config.toml has no initial_extensions list")


def read(text: str) -> list[Entry]:
    """The cogs in the list, in order (each once), and whether each is switched on."""
    lines = text.splitlines()
    start, end = _block(lines)
    entries: dict[str, Entry] = {}
    for line in lines[start + 1:end]:
        match = _ENTRY.match(line)
        if not match:
            continue
        commented, name = bool(match.group(1)), match.group(2).strip()
        if name in entries:
            entries[name].enabled = entries[name].enabled or not commented
        else:
            entries[name] = Entry(name, not commented)
    return list(entries.values())


def available(cogs_dir: Path) -> list[str]:
    """Every cog in the cogs folder: a package with __init__.py, or a module."""
    names = []
    for path in sorted(Path(cogs_dir).iterdir()):
        if path.name.startswith(("_", ".")):
            continue
        if path.is_dir() and (path / "__init__.py").exists():
            names.append(f"cogs.{path.name}")
        elif path.suffix == ".py":
            names.append(f"cogs.{path.stem}")
    return names


def render(text: str, entries: list[Entry]) -> str:
    """config.toml with its initial_extensions block rewritten from entries, everything else untouched."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    start, end = _block(lines)
    indent = "    "
    for line in lines[start + 1:end]:
        if _ENTRY.match(line):
            indent = line[: len(line) - len(line.lstrip())] or indent
            break
    body = [f'{indent}{"" if e.enabled else "#"}"{e.name}",' for e in entries]
    out = lines[:start + 1] + body + lines[end:]
    result = newline.join(out)
    if text.endswith(("\n", "\r\n")):
        result += newline
    # It must still be valid TOML, with exactly the cogs that are switched on.
    loaded = tomli.loads(result)
    bot = loaded.get("bot", loaded)
    if list(bot.get("initial_extensions", [])) != [e.name for e in entries if e.enabled]:
        raise ValueError("the rewritten config.toml doesn't list the cogs it should")
    return result


def apply(entries: list[Entry], enable: set[str], disable: set[str]) -> list[Entry]:
    """The list with these cogs switched on or off (new ones added at the end). Protected cogs stay on."""
    disable = set(disable) - PROTECTED
    out = [Entry(e.name, (e.enabled or e.name in enable) and e.name not in disable) for e in entries]
    known = {e.name for e in out}
    out += [Entry(name, True) for name in sorted(enable) if name not in known]
    for e in out:
        if e.name in PROTECTED:
            e.enabled = True
    return out


def save(path: Path, entries: list[Entry]) -> Path:
    """Writes the list into config.toml, keeping a copy of the old file next to it. Returns the copy's path."""
    path = Path(path)
    with open(path, encoding="utf-8", newline="") as f:     # as it is, line endings included
        text = f.read()
    result = render(text, entries)
    backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copy2(path, backup)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(result, encoding="utf-8", newline="")
    try:
        temporary.replace(path)
    except OSError:
        # config.toml mounted on its own (a Docker bind mount) can't be swapped for another file, only
        # rewritten in place. The backup is already written, so a failure here loses nothing.
        with open(path, "r+", encoding="utf-8", newline="") as f:
            f.seek(0)
            f.write(result)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        temporary.unlink(missing_ok=True)
    return backup
