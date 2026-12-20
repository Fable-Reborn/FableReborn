"""`$ready`: the hand-picked list against the real commands, the rules, and the cog run with stand-ins
for Postgres, Redis and Discord.

Commands are read from the source with `ast`, because some cogs can't be imported everywhere.
"""
from __future__ import annotations

import ast
import asyncio
import json
import math
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from cogs import ready as cog_module
from cogs.ready import Ready, ReadyView
from utils import boot_cogs
from utils import ready as lib
from utils.misc import levels

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400
COOLDOWN_CHECKS = {"user_cooldown": "user", "user_on_cooldown": "user", "next_day_cooldown": "user",
                   "guild_cooldown": "guild", "guild_on_cooldown": "guild"}


# ---- the commands in the source ----------------------------------------------------------------

def _keywords(call):
    out = {}
    for k in call.keywords:
        try:
            out[k.arg] = ast.literal_eval(k.value)
        except ValueError:
            pass
    return out


def source_commands() -> list[dict]:
    """Every command in cogs/: full name, aliases, decorator names and where its cooldown is kept."""
    found = []
    for path in sorted((ROOT / "cogs").rglob("*.py")):
        if "_cog_backups" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except SyntaxError:
            continue
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            parts = {}
            for fn in (n for n in cls.body if isinstance(n, ast.AsyncFunctionDef)):
                entry = {"file": path, "checks": [], "cooldown": None}
                for deco in fn.decorator_list:
                    call = deco if isinstance(deco, ast.Call) else None
                    target = call.func if call else deco
                    name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
                    if name in ("command", "group", "hybrid_command", "hybrid_group") and call:
                        kw = _keywords(call)
                        owner = getattr(target.value, "id", "") if isinstance(target, ast.Attribute) else ""
                        entry.update(name=kw.get("name", fn.name), parent=owner if owner in parts else None,
                                     aliases=kw.get("aliases", []), hidden=kw.get("hidden", False))
                    elif name in COOLDOWN_CHECKS and call:
                        entry["cooldown"] = (COOLDOWN_CHECKS[name], _keywords(call).get("identifier"))
                    else:
                        entry["checks"].append(name)
                if "name" in entry:
                    parent = entry["parent"]
                    entry["full"] = f"{parts[parent]} {entry['name']}" if parent else entry["name"]
                    parts[fn.name] = entry["full"]
                    found.append(entry)
    return found


COMMANDS = source_commands()


class TheListMatchesTheSource(unittest.TestCase):
    def one(self, name):
        matches = [c for c in COMMANDS if c["full"] == name]
        self.assertTrue(matches, f"`{name}` is listed in utils/ready.py but no cog has that command")
        return matches

    def test_every_listed_command_exists_with_the_cooldown_the_list_says(self):
        for activity in lib.ACTIVITIES:
            with self.subTest(activity.command):
                kept = []
                for command in self.one(activity.command):
                    cooldown = command["cooldown"]
                    kept.append((cooldown[0], cooldown[1] or command["full"]) if cooldown else None)
                self.assertIn(activity.cooldown, kept)

    def test_no_staff_or_hidden_commands(self):
        for activity in lib.ACTIVITIES:
            for command in self.one(activity.command):
                self.assertFalse(command["hidden"], activity.command)
                self.assertFalse({"is_gm", "is_owner", "is_god"} & set(command["checks"]), activity.command)

    def test_commands_named_in_hints_exist(self):
        import re
        text = (ROOT / "utils" / "ready.py").read_text(encoding="utf-8")
        names = set(re.findall(r"\{p\}\}?([a-z]+(?: [a-z]+)?)", text))
        self.assertIn("pets equip", names)
        for name in names:
            self.one(name)

    def test_the_name_and_alias_are_free(self):
        mine = [c for c in COMMANDS if c["full"] == "ready"]
        self.assertEqual(len(mine), 1)
        for word in ("ready", "rdy"):
            users = [c for c in COMMANDS if c["parent"] is None and word in (c["name"], *c["aliases"])]
            self.assertEqual(users, mine, word)

    def test_shorthands_are_real_aliases_of_that_command(self):
        for activity in lib.ACTIVITIES:
            if activity.short is None:
                continue
            full, short = activity.command.split(), activity.short.split()
            self.assertEqual(len(full), len(short), activity.command)
            for depth in range(1, len(full) + 1):
                words = {full[depth - 1]}
                for command in self.one(" ".join(full[:depth])):
                    words |= set(command["aliases"])
                self.assertIn(short[depth - 1], words, activity.short)

    def test_listed_once_and_follow_ups_are_listed(self):
        names = [a.command for a in lib.ACTIVITIES]
        self.assertEqual(len(names), len(set(names)))
        for activity in lib.ACTIVITIES:
            self.assertTrue(set(activity.after) <= set(names))

    def test_limits_copied_from_other_cogs_still_match(self):
        battles = (ROOT / "cogs/battles/__init__.py").read_text(encoding="utf-8-sig")
        self.assertIn(f"JURY_TOWER_MIN_LEVEL = {lib.JURY_LEVEL}\n", battles)
        self.assertIn(f"JURY_TOWER_REQUIRED_BATTLE_TOWER_PRESTIGE = {lib.JURY_PRESTIGE}\n", battles)
        rift = (ROOT / "cogs/rift/__init__.py").read_text(encoding="utf-8-sig")
        self.assertIn(f'"min_level": {lib.RIFT_LEVEL},', rift)
        self.assertIn(str(cog_module.ADVENTURE_GRACE).replace("15552000", "15_552_000"),
                      (ROOT / "classes/bot.py").read_text(encoding="utf-8-sig"))

    def test_it_loads_at_boot(self):
        self.assertIn("cogs.ready", boot_cogs.EXTRA_COGS)

    def test_looking_never_runs_checks_or_writes(self):
        tree = ast.parse((ROOT / "cogs/ready/__init__.py").read_text(encoding="utf-8"))
        called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertFalse(called & {"can_run", "invoke", "reinvoke", "set_cooldown", "reset_cooldown", "set",
                                   "setex", "delete", "expire", "execute_command"})


# ---- the rules ---------------------------------------------------------------------------------

NO_PETS = {"total": 0, "home": 0, "equipped": 0, "equipped_home": 0}
ONE_PET = {"total": 1, "home": 1, "equipped": 0, "equipped_home": 0}
BARE = {"loot": 0, "children": 0, "pets": NO_PETS, "battletower": None, "jurytower": None, "gauntlet": None,
        "rift": None, "soulforge": None, "trader": True}


def player(level=1, facts=None, **kwargs):
    return lib.Player(xp=levels[level], facts={**BARE, **(facts or {})}, **{"classes": ["No Class", "No Class"], **kwargs})


def report(p, waits=None, available=lambda name: True):
    return lib.build(p, waits or {}, available)


def ready(r):
    return {a.command for _, group in r.ready for a in group}


def cooling(r):
    return [a.command for _, a in r.cooling]


def locked(r):
    return {a.command: needs for needs, group in r.locked for a in group}


class Rules(unittest.TestCase):
    def test_a_new_player_sees_a_short_everyday_list(self):
        r = report(player())
        text = lib.ready_text(r, lib.EVERYDAY, player(), "$", 0)
        for name in ("class", "adventure 1", "pve", "battletower start", "daily", "cratesdaily", "boosterdaily"):
            self.assertIn(f"`${name}`", text)
        for name in ("tournament", "gauntlet set", "steal", "pray", "pets feed", "date", "status"):
            self.assertNotIn(f"`${name}", text)
        self.assertLess(text.count("\n`"), 10)

    def test_locked_commands_say_what_they_need(self):
        needs = locked(report(player()))
        self.assertIn("Thief", needs["steal"])
        self.assertIn("god", needs["pray"])
        self.assertIn("eggs", needs["pets feed"])
        self.assertIn("level 30", needs["rift enter"])
        self.assertIn("guild", needs["guild adventure"])
        self.assertNotIn("repairforge", needs)     # nothing to repair: not mentioned at all

    def test_class_abilities_follow_the_class_line(self):
        r = report(player(classes=["Assassin", "Squire"]))
        self.assertTrue({"steal", "bless"} <= ready(r))
        self.assertNotIn("class", ready(r))

    def test_second_class(self):
        self.assertIn("level 12", locked(report(player(11, classes=["Mugger", "No Class"])))["class"])
        self.assertIn("class", ready(report(player(12, classes=["Mugger", "No Class"]))))

    def test_pets(self):
        self.assertIn("pets feed", ready(report(player(facts={"pets": ONE_PET}))))
        two = {"total": 2, "home": 2, "equipped": 0, "equipped_home": 0}
        self.assertIn("equipped", locked(report(player(facts={"pets": two})))["pets feed"])
        boarded = {"total": 2, "home": 1, "equipped": 1, "equipped_home": 0}
        self.assertIn("daycare", locked(report(player(facts={"pets": boarded})))["pets feed"])

    def test_towers(self):
        self.assertIn("battletower fight", ready(report(player(facts={"battletower": {"prestige": 0}}))))
        strong = player(50, facts={"battletower": {"prestige": 5}})
        self.assertIn("jurytower start", ready(report(strong)))
        strong.facts["jurytower"] = True
        self.assertIn("jurytower fight", ready(report(strong)))
        self.assertNotIn("jurytower start", ready(report(strong)))

    def test_guild_rank(self):
        self.assertIn("guild adventure", ready(report(player(guild=3, guildrank="Officer"))))
        self.assertIn("officer", locked(report(player(guild=3)))["guild adventure"])

    def test_soulforge(self):
        built = {"crucible_built": True, "forge_condition": 60, "divine_attention": 0, "shards_collected": 2}
        r = report(player(facts={"soulforge": built, "pets": {**ONE_PET, "total": 2}}))
        self.assertTrue({"splice", "repairforge"} <= ready(r))
        self.assertFalse({"eidolithmask", "defendforge"} & ready(r))
        self.assertIn("working", locked(report(player(facts={"soulforge": {**built, "forge_condition": 10}})))["splice"])

    def test_cooldowns_soonest_first_and_scout_waits_for_pve(self):
        r = report(player(classes=["Ranger", "No Class"]), {"daily": 900, "pve": 60, "adventure": math.inf})
        self.assertEqual(cooling(r), ["pve", "scout", "daily", "adventure"])
        self.assertFalse({"daily", "pve", "scout"} & ready(r))
        self.assertIn("no end time set", lib.waiting_text(r, "$", 0))

    def test_unloaded_commands_and_unreadable_facts_are_left_out(self):
        self.assertEqual(ready(report(player(), available=lambda name: name == "pve")), {"pve"})
        blind = lib.Player(classes=["No Class", "No Class"])
        r = report(blind)
        self.assertIn("pve", ready(r))
        self.assertNotIn("pets feed", ready(r) | set(locked(r)))

    def test_only_a_missing_key_counts_as_ready(self):
        self.assertIsNone(lib.seconds_left(-2))
        self.assertEqual(lib.seconds_left(0), 0)
        self.assertEqual(lib.seconds_left(-1), math.inf)

    def test_every_page_fits_an_embed_even_with_a_long_prefix(self):
        p = player(100, {"pets": {"total": 3, "home": 3, "equipped": 1, "equipped_home": 1}, "loot": 4, "children": 2,
                         "battletower": {"prestige": 9}, "jurytower": True, "gauntlet": True,
                         "soulforge": {"crucible_built": True, "forge_condition": 50, "divine_attention": 5,
                                       "shards_collected": 1, "divine_intervention_pending": True}},
                   classes=["Assassin", "Squire"], god="Elysia", guild=1, guildrank="Leader", marriage=5, tier=4)
        waits = {a.command: 100 for a in lib.ACTIVITIES}
        for prefix in ("$", "@A Very Long Bot Name " * 5):
            for text in (*(lib.ready_text(report(p, w), page, p, prefix, 2e9) for page in lib.ON_PAGE for w in ({}, waits)),
                         lib.waiting_text(report(p, waits), prefix, 2e9), lib.waiting_text(report(player()), prefix, 2e9)):
                self.assertLessEqual(len(text), 4096)
        self.assertIn("…and", lib.ready_text(report(p), lib.EVERYTHING, p, "@A Very Long Bot Name " * 9, 0))
        for prefix in ("$", "$alt "):
            for page in lib.ON_PAGE:
                self.assertNotIn("…and", lib.ready_text(report(p), page, p, prefix, 0))

    def test_each_command_is_on_one_page_of_everything(self):
        for a in lib.ACTIVITIES:
            self.assertFalse(a.everyday and a.rare, a.command)
        strong = player(40, classes=["Mugger", "Squire"], race="Elf", cv=1)
        first, second = (lib.ready_text(report(strong, {"rift enter": 60, "pve": 60}), page, strong, "$", 0)
                         for page in (lib.EVERYTHING, lib.LESS_COMMON))
        self.assertIn("`$rift enter` <t:", second)
        self.assertNotIn("rift enter", first)
        self.assertIn("`$pve` <t:", first)
        self.assertNotIn("pve", second)

    def test_shorthand_is_shown_only_when_it_works(self):
        a = next(a for a in lib.ACTIVITIES if a.command == "battletower fight")
        self.assertEqual(lib.call(a, "$", player(), lambda _: True), "`$battletower fight` (`$bt fight`)")
        self.assertEqual(lib.call(a, "$", player(), lambda _: False), "`$battletower fight`")


# ---- the cog -----------------------------------------------------------------------------------

MAIN, ALT, STRANGER = 10, 20, 30
PROFILE = {"xp": 0, "class": ["No Class", "No Class"], "race": "Human", "cv": -1, "god": None, "guild": 0,
           "guildrank": "Member", "marriage": 0, "tier": 0, "reset_points": 2}


class FakePipe:
    def __init__(self, redis):
        self.redis, self.calls = redis, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def ttl(self, key):
        self.calls.append(self.redis.keys.get(key, (None, -2))[1])

    def get(self, key):
        self.calls.append(self.redis.keys.get(key, (None, -2))[0])

    async def execute(self):
        self.redis.trips += 1
        return self.calls


class FakeRedis:
    """Only pipelined reads exist: any write would be an AttributeError."""

    def __init__(self):
        self.keys, self.trips = {}, 0

    def pipeline(self):
        return FakePipe(self)


class FakePool:
    def __init__(self):
        self.profiles, self.facts, self.queries = {}, {}, 0

    async def fetchrow(self, sql, *args):
        self.queries += 1
        assert sql.startswith("SELECT"), sql
        if sql == cog_module.PROFILE_SQL:
            return self.profiles.get(args[0])
        if sql == cog_module.TABLES_SQL:
            return {name: name != "gauntlet" for name in cog_module.FACT_SQL}
        facts = {**BARE, **self.facts.get(args[0], {})}
        return {name: json.dumps(facts[name]) for name in cog_module.FACT_SQL if f" AS {name}" in sql}


def make_bot(missing=()):
    async def tier(user_id):
        return 0

    def get_command(name):
        if name in missing:
            return None
        name = next((a.command for a in lib.ACTIVITIES if a.short == name), name)
        return SimpleNamespace(qualified_name=name, enabled=True, hidden=False, parents=[])

    return SimpleNamespace(pool=FakePool(), redis=FakeRedis(), get_command=get_command, get_cog=lambda name: None,
                           get_effective_donator_tier=tier,
                           config=SimpleNamespace(game=SimpleNamespace(primary_colour=0x123456)))


class FakeCtx:
    clean_prefix = "$"

    def __init__(self, user_id, alt_invoker_id=None):
        self.author = SimpleNamespace(id=user_id, display_name=f"Player{user_id}")
        self.sent = []
        if alt_invoker_id is not None:
            self.alt_invoker_id = alt_invoker_id

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return SimpleNamespace()


class FakeInteraction:
    def __init__(self, user_id):
        self.user, self.response, self.refused, self.edits = SimpleNamespace(id=user_id), self, [], []

    async def send_message(self, content, ephemeral=False):
        assert ephemeral
        self.refused.append(content)

    async def defer(self):
        pass

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


async def press(view, user_id, label):
    interaction = FakeInteraction(user_id)
    if await view.interaction_check(interaction):
        await next(b for b in view.children if b.label == label).callback(interaction)
    return interaction


class TheCommand(unittest.TestCase):
    def run_ready(self, bot, ctx, page=""):
        async def scenario():
            await Ready.ready.callback(Ready(bot), ctx, page)
            return ctx.sent[-1]
        return asyncio.run(scenario())

    def test_no_character(self):
        content, kwargs = self.run_ready(make_bot(), FakeCtx(MAIN))
        self.assertIn("`$create`", content)
        self.assertNotIn("embed", kwargs)

    def test_reads_in_one_redis_trip_and_few_queries(self):
        bot = make_bot(missing=("rift enter",))
        bot.pool.profiles[MAIN] = PROFILE
        bot.redis.keys = {f"cd:{MAIN}:pve": (b"pve", 600), f"cd:{MAIN}:sacrificeexchange": (b"", 50)}
        _, kwargs = self.run_ready(bot, FakeCtx(MAIN))
        self.assertEqual((bot.redis.trips, bot.pool.queries), (1, 3))
        ready_part, coming = kwargs["embed"].description.split("Coming back")
        self.assertIn("`$daily`", ready_part)
        self.assertNotIn("`$pve`", ready_part)
        self.assertIn("`$pve` <t:", coming)

    def test_pages_by_word(self):
        bot = make_bot(missing=("rift enter",))
        bot.pool.profiles[MAIN] = PROFILE
        self.assertIn("`$tournament [prize]`", self.run_ready(bot, FakeCtx(MAIN), "MORE")[1]["embed"].description)
        self.assertIn("Not open to you yet", self.run_ready(bot, FakeCtx(MAIN), "cds")[1]["embed"].description)
        self.assertIn("`$daily`", self.run_ready(bot, FakeCtx(MAIN), "nonsense")[1]["embed"].description)

    def test_adventure_running_and_finished(self):
        bot = make_bot(missing=("rift enter",))
        bot.pool.profiles[MAIN] = PROFILE
        bot.redis.keys = {f"adv:{MAIN}": (b"3", cog_module.ADVENTURE_GRACE + 500)}
        text = self.run_ready(bot, FakeCtx(MAIN))[1]["embed"].description
        self.assertIn("`$status` (`$s`) <t:", text)
        self.assertNotIn("`$adventure", text)
        bot.redis.keys = {f"adv:{MAIN}": (b"3", cog_module.ADVENTURE_GRACE - 5)}
        self.assertIn("`$status` (`$s`): collect", self.run_ready(bot, FakeCtx(MAIN))[1]["embed"].description)

    def test_guild_cooldown_and_adventure(self):
        bot = make_bot(missing=("rift enter",))
        bot.pool.profiles[MAIN] = {**PROFILE, "guild": 7, "guildrank": "Leader"}
        bot.redis.keys = {"guildcd:7:guild adventure": (b"", 900)}
        self.assertIn("`$guild adventure` <t:", self.run_ready(bot, FakeCtx(MAIN))[1]["embed"].description)
        ends = (datetime.utcnow() - timedelta(minutes=1)).isoformat()
        bot.redis.keys["guildadv:7"] = (json.dumps({"end_time": ends}).encode(), DAY)
        self.assertIn("`$guild status`: collect", self.run_ready(bot, FakeCtx(MAIN))[1]["embed"].description)

    def test_rift_run_this_week(self):
        try:
            from cogs.rift import current_rift_week
        except ImportError as error:
            self.skipTest(str(error))
        bot = make_bot()
        bot.pool.profiles[MAIN] = {**PROFILE, "xp": levels[30]}
        self.assertIn("`$rift enter`", self.run_ready(bot, FakeCtx(MAIN), "more")[1]["embed"].description)
        bot.pool.facts[MAIN] = {"rift": {current_rift_week(): False}}
        self.assertIn("`$rift enter` <t:", self.run_ready(bot, FakeCtx(MAIN), "cooldowns")[1]["embed"].description)
        bot.pool.facts[MAIN] = {"rift": {current_rift_week(): True}}
        self.assertIn("`$rift enter`", self.run_ready(bot, FakeCtx(MAIN), "more")[1]["embed"].description)

    def test_alt_list_is_the_alts_and_only_the_two_of_them_can_press(self):
        async def scenario():
            bot = make_bot(missing=("rift enter",))
            bot.pool.profiles = {MAIN: PROFILE, ALT: {**PROFILE, "class": ["Mugger", "No Class"]}}
            bot.redis.keys = {f"cd:{MAIN}:daily": (b"", 500), f"cd:{ALT}:pve": (b"", 500)}
            ctx = FakeCtx(ALT, alt_invoker_id=MAIN)
            await Ready.ready.callback(Ready(bot), ctx, "")
            view: ReadyView = ctx.sent[-1][1]["view"]
            text = view.embed().description
            self.assertIn("`$alt daily`", text)
            self.assertIn("`$alt steal`", text)
            self.assertIn("`$alt pve` <t:", text)

            trips = bot.redis.trips
            refused = await press(view, STRANGER, "Refresh")
            self.assertTrue(refused.refused)
            self.assertFalse(refused.edits)
            self.assertEqual(bot.redis.trips, trips)

            # A quick press reuses what was read; a later one reads the alt again, not the main.
            await press(view, MAIN, "Everything")
            self.assertEqual(bot.redis.trips, trips)
            pressed = await press(view, MAIN, "Less common commands")
            self.assertIn("`$alt tournament", pressed.edits[-1]["embed"].description)
            pressed = await press(view, MAIN, "Back to page 1")
            self.assertIn("`$alt adventure 1` (`$alt a`)", pressed.edits[-1]["embed"].description)
            view.snapshot.taken = time.time() - 60
            bot.redis.keys[f"cd:{ALT}:steal"] = (b"", 70)
            pressed = await press(view, MAIN, "Cooldowns and locked")
            self.assertEqual(bot.redis.trips, trips + 1)
            self.assertIn("`$alt steal` <t:", pressed.edits[-1]["embed"].description)
            self.assertNotIn("`$alt daily`", pressed.edits[-1]["embed"].description)

            # The character is gone: the old list stops.
            view.snapshot.taken = 0
            bot.pool.profiles.clear()
            self.assertIsNone((await press(view, MAIN, "Refresh")).edits[-1]["view"])
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
