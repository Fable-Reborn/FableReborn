"""`$ready` (or `$rdy`): what this character can do right now, for their own level, class, pets and so on.

Opens on a short list of everyday commands: the ready ones, then those coming back. Buttons (or
`$ready all`, `$ready more`, `$ready cooldowns`) show everything on two pages, the second for less common
commands, and everything on cooldown or not open to them yet. `$timers` stays the raw list of every cooldown.

Looking only reads. The cooldown checks set the cooldown when they pass, so this never runs a command's
checks (no `can_run`): it reads the same Redis keys with TTL, all in one pipeline.
The list belongs to `ctx.author`, so through `$alt` it is the alt's, and the main may press its buttons.
utils/ready.py has the commands, the rules for each and the wording.
"""
from __future__ import annotations

import datetime
import json
import logging
import time
from dataclasses import dataclass

import asyncpg
import discord

from discord.ext import commands

from utils import ready as lib
from utils.i18n import _, locale_doc

log = logging.getLogger(__name__)

VIEW_SECONDS = 300
REREAD_SECONDS = 3                # presses closer together than this reuse what was just read
ADVENTURE_GRACE = 15_552_000      # how long a finished adventure's key lives on, see Bot.start_adventure
PAGE_WORDS = {
    **dict.fromkeys(("all", "everything", "full"), lib.EVERYTHING),
    **dict.fromkeys(("more", "rare", "other", "all2"), lib.LESS_COMMON),
    **dict.fromkeys(("cooldown", "cooldowns", "cd", "cds", "timers", "waiting", "locked"), lib.WAITING),
}
PAGES = ((lib.EVERYDAY, "Everyday", "📅"), (lib.EVERYTHING, "Everything", "📜"),
         (lib.WAITING, "Cooldowns and locked", "⏳"))
TITLES = {lib.EVERYDAY: "ready now", lib.EVERYTHING: "everything (page 1 of 2)",
          lib.LESS_COMMON: "everything (page 2 of 2)", lib.WAITING: "not ready yet"}
NO_PINGS = discord.AllowedMentions.none()

PROFILE_SQL = (
    'SELECT "xp", "class", "race", "cv", "god", "guild", "guildrank", "marriage", "tier", "reset_points"'
    ' FROM profile WHERE "user"=$1;'
)
# One small value per table, read together. A table that doesn't exist yet (its cog creates it) is left
# out and the commands that need it aren't listed.
FACT_SQL = {
    "loot": ("loot", 'SELECT to_jsonb(count(*)) FROM loot WHERE "user"=$1'),
    "children": (
        "children",
        'SELECT to_jsonb(count(*)) FROM children c JOIN profile p ON p."user"=$1'
        ' WHERE (c."mother"=p."user" AND c."father"=p."marriage")'
        ' OR (c."father"=p."user" AND c."mother"=p."marriage")',
    ),
    "pets": (
        "monster_pets",
        "SELECT jsonb_build_object('total', count(*),"
        " 'home', count(*) FILTER (WHERE daycare_boarding_id IS NULL),"
        " 'equipped', count(*) FILTER (WHERE equipped),"
        " 'equipped_home', count(*) FILTER (WHERE equipped AND daycare_boarding_id IS NULL))"
        " FROM monster_pets WHERE user_id=$1",
    ),
    "battletower": ("battletower", "SELECT to_jsonb(t) FROM battletower t WHERE t.id=$1"),
    "jurytower": ("jurytower", "SELECT to_jsonb(TRUE) FROM jurytower WHERE id=$1"),
    "gauntlet": ("gauntlet_defenses", "SELECT to_jsonb(TRUE) FROM gauntlet_defenses WHERE user_id=$1"),
    "rift": ("rift_runs", "SELECT jsonb_object_agg(week, retry_available) FROM rift_runs WHERE user_id=$1"),
    "soulforge": ("splicing_quest", "SELECT to_jsonb(q) FROM splicing_quest q WHERE q.user_id=$1"),
}
TABLES_SQL = "SELECT " + ", ".join(
    f"to_regclass('{table}') IS NOT NULL AS {name}" for name, (table, _sql) in FACT_SQL.items()
) + ";"


def facts_sql(names) -> str:
    return "SELECT " + ", ".join(f"({FACT_SQL[name][1]} LIMIT 1) AS {name}" for name in names) + ";"


def acting_ids(ctx) -> frozenset:
    """Who may press a list opened by this command: its author, plus the main behind `$alt`."""
    allowed = {ctx.author.id}
    invoker = getattr(ctx, "alt_invoker_id", None)
    if invoker is not None:
        allowed.add(int(invoker))
    return frozenset(allowed)


@dataclass
class Snapshot:
    player: lib.Player
    report: lib.Report
    fighting: bool
    taken: float


class ReadyView(discord.ui.View):
    """One character's list. Presses read it again, always for `owner_id`, whoever presses."""

    def __init__(self, cog: "Ready", owner_id: int, name: str, allowed: frozenset, prefix: str,
                 snapshot: Snapshot, page: str = lib.EVERYDAY):
        super().__init__(timeout=VIEW_SECONDS)
        self.cog, self.owner_id, self.name, self.allowed, self.prefix = cog, owner_id, name, allowed, prefix
        self.snapshot, self.page = snapshot, page
        self.message: discord.Message | None = None
        self.build()

    def build(self):
        self.clear_items()
        for page, label, emoji in PAGES:
            here = page == (lib.EVERYTHING if self.page == lib.LESS_COMMON else self.page)
            style = discord.ButtonStyle.primary if here else discord.ButtonStyle.secondary
            button = discord.ui.Button(label=label, emoji=emoji, style=style, disabled=here)
            button.callback = self.turn_to(page)
            self.add_item(button)
        refresh = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary)
        refresh.callback = self.redraw
        self.add_item(refresh)
        if self.page in (lib.EVERYTHING, lib.LESS_COMMON):
            first = self.page == lib.EVERYTHING
            turn = discord.ui.Button(label="Less common commands" if first else "Back to page 1",
                                     emoji="▶️" if first else "◀️", style=discord.ButtonStyle.primary, row=1)
            turn.callback = self.turn_to(lib.LESS_COMMON if first else lib.EVERYTHING)
            self.add_item(turn)

    def turn_to(self, page: str):
        async def callback(interaction: discord.Interaction):
            self.page = page
            await self.redraw(interaction)
        return callback

    def embed(self) -> discord.Embed:
        snap = self.snapshot
        if self.page == lib.WAITING:
            text = lib.waiting_text(snap.report, self.prefix, snap.taken, self.cog.has_short)
        else:
            text = lib.ready_text(snap.report, self.page, snap.player, self.prefix, snap.taken, self.cog.has_short)
        embed = discord.Embed(
            title=f"{discord.utils.escape_markdown(self.name)[:200]}: {TITLES[self.page]}",
            description=text,
            colour=self.cog.bot.config.game.primary_colour,
        )
        if snap.fighting:
            embed.add_field(name="You're in a battle", value="Some fights only start once it's over.", inline=False)
        embed.set_footer(text=f"Level {snap.player.level} · {self.prefix[:100]}help <command> explains any of these")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.allowed:
            return True
        await interaction.response.send_message("This list isn't yours. Open your own with the `ready` command.",
                                                ephemeral=True)
        return False

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def redraw(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if time.time() - self.snapshot.taken >= REREAD_SECONDS:
            snapshot = await self.cog.snapshot(self.owner_id)
            if snapshot is None:      # the character was deleted meanwhile
                self.stop()
                return await interaction.edit_original_response(
                    content="This character no longer exists.", embed=None, view=None)
            self.snapshot = snapshot
        self.build()
        await interaction.edit_original_response(embed=self.embed(), view=self, allowed_mentions=NO_PINGS)


class Ready(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def available(self, name: str) -> bool:
        """The command is loaded, switched on and not hidden, and so are the groups it sits in."""
        command = self.bot.get_command(name)
        if command is None or command.qualified_name != name:
            return False
        return all(c.enabled and not c.hidden for c in (command, *command.parents))

    def has_short(self, activity: lib.Activity) -> bool:
        """The shorthand really runs this command on the running bot."""
        command = self.bot.get_command(activity.short)
        return command is not None and command.qualified_name == activity.command

    # ---- reading (never writing) -----------------------------------------------------------------

    async def read_player(self, user_id: int) -> lib.Player | None:
        row = await self.bot.pool.fetchrow(PROFILE_SQL, user_id)
        if row is None:
            return None
        try:
            tier = int(row["tier"] or 0)
        except (TypeError, ValueError):
            tier = 0
        if tier < 1:      # supporters and boosters whose role hasn't been saved to the profile yet
            try:
                tier = int(await self.bot.get_effective_donator_tier(user_id) or 0)
            except Exception:
                log.warning("could not look up the supporter tier of %s", user_id, exc_info=True)
        return lib.Player(
            xp=int(row["xp"] or 0), classes=list(row["class"] or []), race=row["race"], cv=row["cv"],
            god=row["god"], guild=int(row["guild"] or 0), guildrank=row["guildrank"],
            marriage=int(row["marriage"] or 0), tier=tier, reset_points=int(row["reset_points"] or 0),
            facts=await self.read_facts(user_id),
        )

    async def read_facts(self, user_id: int) -> dict:
        facts = {}
        try:
            tables = await self.bot.pool.fetchrow(TABLES_SQL)
            names = [name for name in FACT_SQL if tables[name]]
            if names:
                row = await self.bot.pool.fetchrow(facts_sql(names), user_id)
                facts = {n: json.loads(row[n]) if isinstance(row[n], (str, bytes)) else row[n] for n in names}
        except asyncpg.PostgresError:
            log.exception("could not read what %s has for $ready", user_id)
        trading = self.bot.get_cog("Trading")
        if trading is not None and self.available("trader"):
            facts["trader"] = (await trading._check_trader_access(user_id))[0]
        return facts

    async def read_waits(self, user_id: int, player: lib.Player) -> dict[str, float]:
        """Seconds left per command that can't be used yet. Also notes the adventures on `player`."""
        keyed = {}
        for activity in lib.ACTIVITIES:
            if activity.cooldown is not None:
                scope, key = activity.cooldown
                keyed[activity.command] = f"cd:{user_id}:{key}" if scope == "user" else f"guildcd:{player.guild}:{key}"
        async with self.bot.redis.pipeline() as pipe:
            for key in keyed.values():
                pipe.ttl(key)
            pipe.ttl(f"adv:{user_id}")
            pipe.get(f"adv:{user_id}")
            pipe.get(f"guildadv:{player.guild}")
            *ttls, adventure_ttl, adventure, guild_adventure = await pipe.execute()

        waits = {}
        for command, ttl in zip(keyed, ttls):
            left = lib.seconds_left(ttl)
            if left is not None:
                waits[command] = left
        if adventure is not None:
            player.adventure = int(adventure)
            if (left := int(adventure_ttl) - ADVENTURE_GRACE) > 0:
                waits["status"] = left
        if player.guild and guild_adventure is not None:
            player.guild_adventure = True
            ends = datetime.datetime.fromisoformat(json.loads(guild_adventure)["end_time"])
            if (left := (ends - datetime.datetime.utcnow()).total_seconds()) > 0:
                waits["guild status"] = left
        if self.available("rift enter"):
            from cogs.rift import current_rift_week, next_rift_reset

            # One run a week, kept in rift_runs; a row with retry_available may be played again.
            if (player.facts.get("rift") or {}).get(current_rift_week()) is False:
                waits["rift enter"] = (next_rift_reset() - datetime.datetime.utcnow()).total_seconds()
        return waits

    async def snapshot(self, user_id: int) -> Snapshot | None:
        player = await self.read_player(user_id)
        if player is None:
            return None
        waits = await self.read_waits(user_id, player)
        battles = self.bot.get_cog("Battles")
        fighting = bool(battles and await battles.is_player_in_fight(user_id))
        return Snapshot(player, lib.build(player, waits, self.available), fighting, time.time())

    # ---- the command -----------------------------------------------------------------------------

    @commands.command(aliases=["rdy"], brief=_("See what you can do right now"))
    @locale_doc
    async def ready(self, ctx, page: str = ""):
        _(
            """`[page]` - `all` for every command, `more` for the less common ones, `cooldowns` for what is on cooldown or locked

            Shows the everyday commands your character can use right now, with a few words on each, and when the others come back. The list fits your level, class, god, guild, marriage and pets.

            The buttons under it show the less common commands, and what you can still unlock.
            Looking never uses up a cooldown. `{prefix}rdy` is the short version."""
        )
        # Through `$alt` every command has to be typed as `$alt <command>` too.
        through_alt = getattr(ctx, "alt_invoker_id", None) is not None
        prefix = f"{ctx.clean_prefix}alt " if through_alt else ctx.clean_prefix
        snapshot = await self.snapshot(ctx.author.id)
        if snapshot is None:
            return await ctx.send(
                _("You don't have a character yet. Make one with `{prefix}create`, then try `{prefix}ready` again.")
                .format(prefix=prefix))
        view = ReadyView(self, ctx.author.id, ctx.author.display_name, acting_ids(ctx), prefix, snapshot,
                         PAGE_WORDS.get(page.lower(), lib.EVERYDAY))
        view.message = await ctx.send(embed=view.embed(), view=view, allowed_mentions=NO_PINGS)


async def setup(bot):
    await bot.add_cog(Ready(bot))
