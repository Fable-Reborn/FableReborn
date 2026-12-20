"""What `$ready` lists, who each command is for, and how the pages read.

ACTIVITIES is a hand-picked list of gameplay commands; the `everyday` ones are the short list `$ready`
opens on, and the `rare` ones the second page of everything. `scope` and `key` say where a command keeps its cooldown: `cd:<user>:<key>`,
`guildcd:<guild>:<key>`, or (scope None) no cooldown of its own. tests/test_ready.py checks every entry
against the command's decorators, so a renamed command or a moved cooldown fails there instead of
showing a wrong answer.

A rule looks at the player and answers None (they can use it), HIDE (it isn't for them right now), or a
short "what it takes" text. Text may use `{p}` for the prefix. Discord-free so the tests can share it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from classes.classes import Paladin, Ranger, SantasHelper, Thief
from classes.classes import from_string as class_from_string
from utils.misc import xptolevel

HIDE = object()
MAX_ADVENTURE = 100
JURY_LEVEL, JURY_PRESTIGE = 50, 5     # same as JURY_TOWER_* in cogs/battles
SECOND_CLASS_LEVEL = 12
RIFT_LEVEL = 30                       # the easiest difficulty in cogs/rift
DESCRIPTION_LIMIT = 4096
# The pages. LESS_COMMON is the second page of everything.
EVERYDAY, EVERYTHING, LESS_COMMON, WAITING = "everyday", "everything", "less common", "waiting"


class Unknown(Exception):
    """A fact that couldn't be read, so nothing can be said about commands that need it."""


@dataclass
class Player:
    """The character the list is for. `facts` holds one entry per table read in cogs/ready."""
    xp: int = 0
    classes: list[str] = field(default_factory=list)
    race: str = "Human"
    cv: int = -1
    god: str | None = None
    guild: int = 0
    guildrank: str = "Member"
    marriage: int = 0
    tier: int = 0
    reset_points: int = 0
    adventure: int | None = None          # number of the adventure they're on, finished or not
    guild_adventure: bool = False         # their guild is on one, finished or not
    facts: dict = field(default_factory=dict)

    @property
    def level(self) -> int:
        return int(xptolevel(self.xp))

    @property
    def officer(self) -> bool:
        return self.guildrank in ("Leader", "Officer")

    def fact(self, name: str):
        if name not in self.facts:
            raise Unknown(name)
        return self.facts[name]

    def in_line(self, line) -> bool:
        return any(c and c.in_class_line(line) for c in map(class_from_string, self.classes))


# ---- rules -------------------------------------------------------------------------------------

def anyone(p: Player):
    return None


def when(condition: bool, otherwise=HIDE):
    return None if condition else otherwise


def class_line(line, name: str):
    return lambda p: when(p.in_line(line), f"the {name} class, from `{{p}}class`")


def has_god(p: Player):
    return when(bool(p.god), "a god, from `{p}follow`")


def married(p: Player):
    return when(bool(p.marriage), "being married, from `{p}propose`")


def has_children(p: Player):
    return married(p) or when(p.fact("children") > 0, "a child, from `{p}child`")


def officer(p: Player):
    if not p.guild:
        return "a guild, see `{p}guild`"
    return when(p.officer, "being a guild officer or leader")


def guild_adventure(p: Player):
    return officer(p) or when(not p.guild_adventure)


EQUIP_A_PET = "an equipped pet, from `{p}pets equip <id>`"


def pet_ready(p: Player):
    """The pet commands act on the equipped pet, or on your only pet."""
    pets = p.fact("pets")
    if not pets["total"]:
        return "a pet: eggs drop in `{p}pve`"
    if not pets["equipped"] and pets["total"] != 1:
        return EQUIP_A_PET
    home = pets["equipped_home"] if pets["equipped"] else pets["home"]
    return when(home > 0, "your pet back from daycare")


def jury_tower(started: bool):
    def rule(p: Player):
        tower = p.fact("battletower") or {}
        if p.level < JURY_LEVEL or (tower.get("prestige") or 0) < JURY_PRESTIGE:
            return f"level {JURY_LEVEL} and Battle Tower prestige {JURY_PRESTIGE}"
        return when(bool(p.fact("jurytower")) == started)
    return rule


def pick_class(p: Player):
    slots = [class_from_string(c) is not None for c in p.classes] + [False, False]
    if not slots[0]:
        return None
    if slots[1]:
        return HIDE
    return when(p.level >= SECOND_CLASS_LEVEL, f"level {SECOND_CLASS_LEVEL} for a second class")


def forge(p: Player) -> dict | None:
    row = p.fact("soulforge")
    return row if row and row.get("crucible_built") else None


def splice(p: Player):
    built = forge(p)
    if not built:
        return "a Soulforge, started with `{p}soulforge`"
    if (built.get("forge_condition") or 0) <= 10:
        return "a working Soulforge, from `{p}repairforge`"
    return when(p.fact("pets")["total"] >= 2, "two pets")


def forge_needs(test: Callable[[dict], bool]):
    def rule(p: Player):
        built = forge(p)
        return when(bool(built) and test(built))
    return rule


# ---- the list ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Activity:
    command: str                      # full name, e.g. "pets feed"
    what: str                         # a few words for a newcomer
    rule: Callable = anyone
    scope: str | None = "user"        # "user", "guild" or None
    key: str | None = None            # only when the cooldown isn't kept under the command's name
    usage: str = ""
    after: tuple[str, ...] = ()       # commands that must be off cooldown too
    everyday: bool = False            # on the short list
    rare: bool = False                # on the second page of everything
    short: str | None = None          # the shorthand players use for it, e.g. "bt fight"

    @property
    def cooldown(self) -> tuple[str, str] | None:
        return (self.scope, self.key or self.command) if self.scope else None


GROUPS: tuple[tuple[str, tuple[Activity, ...]], ...] = (
    ("⭐ Your character", (
        Activity("class", "pick a class, the first pick is free", pick_class, everyday=True),
        Activity("race", "pick your race, the first pick is free",
                 lambda p: when(p.race == "Human" and p.cv == -1), rare=True),
        Activity("follow", "choose a god, it changes your luck",
                 lambda p: when(not p.god and p.reset_points >= 0), rare=True),
    )),
    ("🗺️ Adventures", (
        Activity("status", "collect your finished adventure", lambda p: when(p.adventure is not None),
                 scope=None, everyday=True, short="s"),
        Activity("adventure", "go on a timed adventure for gold, XP and items",
                 lambda p: when(p.adventure is None), scope=None, usage="<1-{max_adventure}>", everyday=True,
                 short="a"),
        Activity("activeadventure", "explore a maze for treasure", short="aa"),
        Activity("quests", "see your quests and pick up new ones", scope=None),
        Activity("bounties", "see the bounty board and your progress", scope=None, short="bounty"),
        Activity("trivia", "answer a trivia question, just for fun", scope=None, rare=True, short="tr"),
    )),
    ("⚔️ Fighting", (
        Activity("pve", "fight a monster for XP, and maybe an egg", everyday=True),
        Activity("scout", "peek at your next monster and reroll it", class_line(Ranger, "Ranger"), after=("pve",)),
        Activity("battletower start", "begin climbing the Battle Tower",
                 lambda p: when(not p.fact("battletower")), scope=None, everyday=True, short="bt start"),
        Activity("battletower fight", "fight your current Battle Tower floor",
                 lambda p: when(bool(p.fact("battletower"))), everyday=True, short="bt fight"),
        Activity("jurytower start", "begin the Jury Tower", jury_tower(False), scope=None,
                 short="jt start", rare=True),
        Activity("jurytower fight", "fight your current Jury Tower floor", jury_tower(True), short="jt fight"),
        Activity("rift enter", "your one Rift run this week",
                 lambda p: when(p.level >= RIFT_LEVEL, f"level {RIFT_LEVEL}"), scope=None, rare=True),
        Activity("gauntlet set", "save your defense so you can join the Gauntlet",
                 lambda p: when(not p.fact("gauntlet")), scope=None, rare=True),
        Activity("gauntlet attack", "attack another player's saved defense",
                 lambda p: when(bool(p.fact("gauntlet")))),
        Activity("dragonchallenge party", "take on the Ice Dragon with up to 3 others", short="d p"),
        Activity("couples_battletower start", "climb a tower with your partner", married,
                 short="cbt start", rare=True),
        Activity("battle", "quick arena fight, with a bet if you like", usage="[gold]"),
        Activity("raidbattle", "fight another player with your full build"),
        Activity("tournament", "host a tournament", usage="[prize]", rare=True),
        Activity("raidtournament", "host a tournament fought with full builds", usage="[prize]", rare=True),
        Activity("juggernaut", "host a fight of everyone against one Juggernaut", usage="[prize]", rare=True),
        Activity("petstournament", "host a tournament for pets",
                 lambda p: pet_ready(p) or when(p.fact("pets")["equipped"] > 0, EQUIP_A_PET),
                 usage="[prize]", rare=True),
    )),
    ("📅 Daily and regular rewards", (
        Activity("daily", "your daily reward", everyday=True),
        Activity("cratesdaily", "free crates every 12 hours", everyday=True, short="vote"),
        Activity("boosterdaily", "a free booster every day", everyday=True),
        Activity("pray", "pray for favor, once a day", has_god, everyday=True),
        Activity("redeemweapontokens", "5 weapon tokens every 32 days",
                 lambda p: when(p.tier >= 1, "being a supporter or server booster"), short="redeemtokens", rare=True),
    )),
    ("💰 Gold and class skills", (
        Activity("steal", "try to steal gold from a random player", class_line(Thief, "Thief"), everyday=True),
        Activity("bless", "give another player bonus adventure XP", class_line(Paladin, "Paladin"),
                 usage="@player", everyday=True, short="bl"),
        Activity("gift", "send another player a gift crate", lambda p: when(p.in_line(SantasHelper)),
                 usage="@player", rare=True),
        Activity("exchange", "turn your loot into gold or XP", lambda p: when(p.fact("loot") > 0),
                 key="sacrificeexchange", short="ex"),
        Activity("sacrifice", "give your loot to your god for favor",
                 lambda p: when(p.fact("loot") > 0 and bool(p.god))),
        Activity("trader", "see what the Trader is selling",
                 lambda p: when(p.fact("trader"), "better faction standing with the Trader")),
        Activity("merge", "improve an item by using up a similar one", usage="<item id> <item id>", rare=True),
        Activity("upgradeweapon", "pay gold to raise an item's stat by 1", usage="<item id>", rare=True,
                 short="upgrade"),
    )),
    ("🐾 Pets", (
        Activity("pets feed", "feed your pet (costs gold)", pet_ready, everyday=True),
        Activity("pets train", "train your pet for XP", pet_ready, everyday=True),
        Activity("pets pet", "pet your pet", pet_ready),
        Activity("pets play", "play with your pet", pet_ready),
        Activity("pets treat", "give your pet a treat", pet_ready),
    )),
    ("❤️ Family", (
        Activity("date", "take your partner out", married, everyday=True),
        Activity("familyevent", "see what your children get up to", has_children, everyday=True, short="fe"),
        Activity("child", "try for a child", married, rare=True),
    )),
    ("🏰 Guild", (
        Activity("guild status", "collect your guild's finished adventure",
                 lambda p: when(bool(p.guild) and p.officer and p.guild_adventure), scope=None, everyday=True),
        Activity("guild adventure", "start a guild adventure for guild gold", guild_adventure, scope="guild",
                 everyday=True),
        Activity("guild battle", "challenge another guild", officer, scope="guild",
                 usage="@officer <gold> <fighters>", rare=True),
    )),
    ("🔮 Soulforge", (
        Activity("splice", "fuse two pets into a new one", splice, usage="<pet id> <pet id>", rare=True),
        Activity("defendforge", "defend your Soulforge, it's under attack",
                 forge_needs(lambda f: bool(f.get("divine_intervention_pending"))), rare=True),
        Activity("repairforge", "repair your Soulforge (costs gold)",
                 forge_needs(lambda f: (f.get("forge_condition") or 0) < 100), rare=True),
        Activity("eidolithmask", "spend an Eidolith Shard to hide your Soulforge from the gods",
                 forge_needs(lambda f: (f.get("divine_attention") or 0) > 0 and (f.get("shards_collected") or 0) > 0),
                 rare=True),
    )),
)
ACTIVITIES: tuple[Activity, ...] = tuple(a for _, group in GROUPS for a in group)


# ---- sorting it for one player -----------------------------------------------------------------

@dataclass
class Report:
    ready: list[tuple[str, list[Activity]]]      # by group, empty groups left out
    cooling: list[tuple[float, Activity]]        # seconds left, soonest first (inf: no end known)
    locked: list[tuple[str, list[Activity]]]     # by what it takes


def build(player: Player, waits: dict[str, float], available: Callable[[str], bool]) -> Report:
    """Sort every activity whose command is `available` into ready, cooling down and locked.

    `waits` maps a command to the seconds left before it can be used; commands that can be used
    now aren't in it."""
    ready, cooling, locked = [], [], {}
    for title, group in GROUPS:
        usable = []
        for activity in group:
            if not available(activity.command):
                continue
            try:
                verdict = activity.rule(player)
            except Unknown:
                continue
            if verdict is HIDE:
                continue
            if verdict is not None:
                locked.setdefault(verdict, []).append(activity)
                continue
            left = [waits[name] for name in (activity.command, *activity.after) if name in waits]
            if left:
                cooling.append((max(left), activity))
            else:
                usable.append(activity)
        if usable:
            ready.append((title, usable))
    cooling.sort(key=lambda item: item[0])
    return Report(ready, cooling, list(locked.items()))


def seconds_left(ttl) -> float | None:
    """A Redis TTL as the cooldown checks read it: only -2 (no key) means the command can be used."""
    ttl = int(ttl)
    if ttl == -2:
        return None
    return math.inf if ttl < 0 else float(ttl)


# ---- the text ----------------------------------------------------------------------------------

def fit(lines: list[str], limit: int = DESCRIPTION_LIMIT) -> str:
    """The lines joined, cut at a whole line with "…and N more" if they're over the limit."""
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > limit - 30:
            break
        kept.append(line)
        used += len(line) + 1
    left = sum(1 for line in lines[len(kept):] if line.startswith(("`", "•")))
    while kept and (not kept[-1] or kept[-1].startswith("**")):      # no heading with nothing under it
        kept.pop()
    return "\n".join([*kept, f"…and {left} more"])


HasShort = Callable[[Activity], bool]      # whether the running bot knows this command's shorthand


def bare(activity: Activity, prefix: str) -> str:
    return f"`{prefix}{activity.command}`"


def shorthand(activity: Activity, prefix: str, has_short: HasShort) -> str:
    return f" (`{prefix}{activity.short}`)" if activity.short and has_short(activity) else ""


def call(activity: Activity, prefix: str, player: Player, has_short: HasShort) -> str:
    """The command with what to type after it, then its shorthand if it has one."""
    usage = activity.usage.replace("{max_adventure}", str(max(1, min(player.level, MAX_ADVENTURE))))
    usage = usage.replace("<1-1>", "1")
    return f"`{prefix}{activity.command}{' ' + usage if usage else ''}`{shorthand(activity, prefix, has_short)}"


def when_text(seconds: float, now: float) -> str:
    """A Discord timestamp: it counts down by itself, so an old message never shows a wrong time."""
    return "no end time set" if math.isinf(seconds) else f"<t:{math.ceil(now + seconds)}:R>"


def cooling_lines(cooling, prefix: str, now: float, has_short: HasShort) -> list[str]:
    return [f"{bare(a, prefix)}{shorthand(a, prefix, has_short)} {when_text(seconds, now)}" for seconds, a in cooling]


ON_PAGE: dict[str, Callable[[Activity], bool]] = {
    EVERYDAY: lambda a: a.everyday,
    EVERYTHING: lambda a: not a.rare,
    LESS_COMMON: lambda a: a.rare,
}


def ready_text(report: Report, page: str, player: Player, prefix: str, now: float,
               has_short: HasShort = lambda activity: True) -> str:
    """The page's commands that are ready, by group, then the ones coming back."""
    shown = ON_PAGE[page]
    lines = []
    for title, group in report.ready:
        group = [a for a in group if shown(a)]
        if group:
            lines += [""] if lines else []
            lines += [f"**{title}**", *(f"{call(a, prefix, player, has_short)}: {a.what}" for a in group)]
    lines = lines or ["Nothing here is ready right now."]
    cooling = [(seconds, a) for seconds, a in report.cooling if shown(a)]
    if cooling:
        lines += ["", "**⏳ Coming back**", *cooling_lines(cooling, prefix, now, has_short)]
    return fit(lines)


def waiting_text(report: Report, prefix: str, now: float,
                 has_short: HasShort = lambda activity: True) -> str:
    lines = ["**⏳ On cooldown**", *(cooling_lines(report.cooling, prefix, now, has_short) or ["Nothing."])]
    if report.locked:
        lines += ["", "**🔒 Not open to you yet**"]
        for needs, group in report.locked:
            names = ", ".join(bare(a, prefix) for a in group)
            lines.append(f"• {names}: needs {needs.replace('{p}', prefix)}")
    return fit(lines)
