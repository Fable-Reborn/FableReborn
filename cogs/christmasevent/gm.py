"""GM tools for the Christmas event: give missed calendar days, and make up for bugs.

Every gift is written to the log (and the calendar's claim table with source 'gm:<id>'), and a
day given this way is paid exactly like a normal claim, including the full-calendar bonus. Gifts
do not hit Krampus, so they cannot move the team race.
"""

import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands

from utils.checks import is_gm

from . import common, store
from .calendar import logic as calendar_logic
from .calendar.logic import DAYS, CalendarError
from .common import reward_line

log = logging.getLogger(__name__)

# What `$eventgift` can give, and the most per gift (a typo guard, not a limit on generosity).
GIFT_KINDS = {
    "snowflakes": ("snowflakes", 50000),
    "coal": ("coal", 100),
    "shard": ("shard", 3),
    "potion": ("pet_xp_potion", 10),
    "common": ("crate:common", 50),
    "uncommon": ("crate:uncommon", 50),
    "rare": ("crate:rare", 25),
    "magic": ("crate:magic", 25),
    "legendary": ("crate:legendary", 10),
    "fortune": ("crate:fortune", 10),
    "divine": ("crate:divine", 5),
    "mystery": ("crate:mystery", 25),
    "krampus": (common.KRAMPUS_EGG, 1),
}
ALIASES = {"flakes": "snowflakes", "snowflake": "snowflakes", "shards": "shard", "petxp": "potion",
           "pet_xp_potion": "potion", "potions": "potion", "krampuspet": "krampus", "krampusegg": "krampus"}


def parse_days(text: str, today: int, claimed: set) -> list:
    """'missed' -> every open day they have not claimed; else '6 7 9:2' -> [(6, 0), (7, 0), (9, 1)]."""
    if text.strip().lower() in ("missed", "all"):
        return [(day, 0) for day in calendar_logic.unlocked_days(today) if day not in claimed]
    picks = []
    for token in text.replace(",", " ").split():
        day_text, _, option_text = token.partition(":")
        if not day_text.isdigit() or (option_text and not option_text.isdigit()):
            raise CalendarError(f"`{token}` is not a day. Use numbers like `6 7 9:2`, or `missed`.")
        day, option = int(day_text), int(option_text or 1) - 1
        if day not in DAYS:
            raise CalendarError(f"Day {day} is not on the calendar.")
        if day > today:
            raise CalendarError(f"Day {day} has not unlocked yet, so it can't be given early.")
        if not 0 <= option < len(DAYS[day]):
            raise CalendarError(f"Day {day} has {len(DAYS[day])} option(s).")
        picks.append((day, option))
    if not picks:
        raise CalendarError("Name the days to give, like `6 7`, or `missed`.")
    return picks


class ConfirmReset(discord.ui.View):
    """Yes / No for the snowflake reset. Only the GM who asked can press it."""

    def __init__(self, gm_id: int):
        super().__init__(timeout=60)
        self.gm_id = gm_id
        self.confirmed = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.gm_id:
            await interaction.response.send_message("Only the GM who asked can confirm this.", ephemeral=True)
            return False
        return True

    async def _answer(self, interaction: discord.Interaction, yes: bool):
        self.confirmed = yes
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="Reset everyone to 0", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _button):
        await self._answer(interaction, True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _button):
        await self._answer(interaction, False)


class ChristmasGM(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.gift_log: list = []  # (gm id, player id, what, why)

    def _record(self, gm_id: int, user_id: int, what: str, why: str) -> None:
        self.gift_log.append((gm_id, user_id, what, why))
        log.info("Christmas GM gift: %s gave %s %s (%s)", gm_id, user_id, what, why or "no reason given")

    @commands.command(name="calendargift", aliases=["calgift"])
    @is_gm()
    async def calendar_gift(self, ctx, member: discord.Member, days: str, *, why: str = ""):
        """[GM] Give a player calendar days they missed: `calendargift @p missed` or `calendargift @p 6 7 9:2`.

        `9:2` means the second option on a pick day. Days are paid like a normal claim (and count
        toward the full-calendar bonus) but don't hit Krampus. Use quotes for several days: "6 7".
        """
        calendar = self.bot.get_cog("ChristmasCalendar")
        if calendar is None:
            return await ctx.send("The calendar isn't loaded.")
        today = calendar._today()
        claimed = set(calendar.claims.get(member.id, {}))
        try:
            picks = parse_days(days, today, claimed)
        except CalendarError as error:
            return await ctx.send(str(error))
        if not picks:
            return await ctx.send(f"{member.display_name} has nothing missed. Every open day is claimed.")
        given, skipped, bonus_note = [], [], ""
        for day, option in picks:
            try:
                rewards, bonus, extra = await calendar._record_claim(member.id, day, option, source=f"gm:{ctx.author.id}", check=False)
            except CalendarError as error:
                skipped.append(f"day {day} ({error})")
                continue
            except store.NoCharacter:
                return await ctx.send(f"{member.display_name} has no character, so nothing can be given.")
            surprise = f" + {extra.replace('_', ' ')}" if extra else ""
            given.append(f"Day {day}: " + ", ".join(reward_line(kind, amount) for kind, amount in rewards) + surprise)
            if bonus:
                bonus_note = "\n🏅 That completed their calendar: " + ", ".join(reward_line(k, a) for k, a in bonus)
            self._record(ctx.author.id, member.id, f"calendar day {day} option {option + 1}", why)
        lines = [f"🎁 Gave **{member.display_name}** {len(given)} calendar day(s)" + (f" ({why})" if why else "") + ":"]
        lines += given or ["Nothing new."]
        if skipped:
            lines.append("Skipped: " + "; ".join(skipped))
        if common.TEST_MODE:
            lines.append("🧪 Test mode: nothing real was granted.")
        await ctx.send(("\n".join(lines) + bonus_note)[:1900], allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="eventgift", aliases=["xmasgift"])
    @is_gm()
    async def event_gift(self, ctx, member: discord.Member, reward: str, amount: int, *, why: str = ""):
        """[GM] Make up for a bug: `eventgift @p <reward> <amount> [why]`.

        Rewards: snowflakes, coal, shard, potion, krampus (a Krampus pet egg, one at a time), or a
        crate tier (common, uncommon, rare, magic, legendary, fortune, divine, mystery).
        """
        name = ALIASES.get(reward.lower(), reward.lower())
        if name not in GIFT_KINDS:
            return await ctx.send("Rewards: " + ", ".join(GIFT_KINDS) + ".")
        kind, most = GIFT_KINDS[name]
        if not 1 <= amount <= most:
            return await ctx.send(f"Give between 1 and {most:,} {name} at a time.")
        if kind == "coal":
            calendar = self.bot.get_cog("ChristmasCalendar")
            if calendar is None:
                return await ctx.send("The calendar isn't loaded.")
            await calendar.give_coal(member.id, amount)
        elif kind == "shard":
            boss = self.bot.get_cog("ChristmasBoss")
            if boss is None:
                return await ctx.send("Krampus isn't loaded.")
            for _ in range(amount):
                boss.add_shard(member.id)
        elif not common.TEST_MODE:
            try:
                async with self.bot.pool.acquire() as conn:
                    async with conn.transaction():
                        await store.grant(conn, member.id, kind, amount)
            except store.NoCharacter:
                return await ctx.send(f"{member.display_name} has no character, so nothing can be given.")
        what = reward_line(kind, amount) if kind not in ("coal", "shard") else f"{amount} {name}"
        self._record(ctx.author.id, member.id, what, why)
        note = "\n🧪 Test mode: nothing real was granted." if common.TEST_MODE and kind not in ("coal", "shard") else ""
        await ctx.send(
            f"🎁 Gave **{member.display_name}** {what}" + (f" ({why})" if why else "") + "." + note,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="eventgifts")
    @is_gm()
    async def event_gifts(self, ctx):
        """[GM] The latest GM gifts since the bot started (all gifts are also in the bot log)."""
        if not self.gift_log:
            return await ctx.send("No GM gifts yet.")
        lines = [f"<@{gm}> → <@{user}>: {what}" + (f" ({why})" if why else "") for gm, user, what, why in self.gift_log[-15:]]
        await ctx.send("\n".join(reversed(lines))[:1900], allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="snowflakereset")
    @is_gm()
    async def snowflake_reset(self, ctx):
        """[GM] Set every player's snowflakes to 0 before the event starts. Saves a backup table first.

        The Christmas shop has no stock to reset: crates and bundles are unlimited, and each theme
        can be bought once per player (owning it is what stops a second buy)."""
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return await ctx.send("No database.")
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COUNT(*) AS players, COALESCE(SUM(snowflakes), 0) AS total FROM profile WHERE snowflakes <> 0;"
            )
        if not row["players"]:
            return await ctx.send("Nobody has any snowflakes. Nothing to reset.")
        view = ConfirmReset(ctx.author.id)
        prompt = await ctx.send(
            f"⚠️ This sets **{row['players']:,}** players' snowflakes to 0 ({row['total']:,} snowflakes in all). "
            "A backup table is saved first. Are you sure?",
            view=view,
        )
        await view.wait()
        if not view.confirmed:
            return await prompt.edit(content="Snowflake reset cancelled. Nothing changed.", view=None)
        backup = "christmas_snowflake_backup_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        async with pool.acquire() as conn:
            async with conn.transaction():
                # The name is built from the clock only, never from user input.
                await conn.execute(
                    f'CREATE TABLE {backup} AS SELECT "user", snowflakes FROM profile WHERE snowflakes <> 0;'
                )
                done = await conn.execute("UPDATE profile SET snowflakes = 0 WHERE snowflakes <> 0;")
        log.warning("Christmas GM: %s reset all snowflakes (%s); backup in %s", ctx.author.id, done, backup)
        await prompt.edit(
            content=f"❄️ Done. **{row['players']:,}** players are back to 0 snowflakes. Backup table: `{backup}`.",
            view=None,
        )
