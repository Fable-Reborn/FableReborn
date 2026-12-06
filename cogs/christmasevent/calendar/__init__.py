"""Advent shelf: 25 presents, one a day, the same gifts for everyone, unlocked at 00:00 UTC.

Part of the christmasevent cog. Each present also rolls a surprise (golden, or coal; see extras.py),
and opening it hits Krampus for the player's team.
"""

import io
import logging
import random
from datetime import datetime, timezone
from typing import Optional

import discord
from discord.ext import commands

from utils.checks import is_gm

from .. import common, store
from ..common import CALENDAR_DAMAGE, acting_ids, ctx_can_play, denied_text, icon_file, owner_check, reward_line
from ..shelf import render_shelf
from . import logic
from .extras import EXTRAS, is_golden, roll_extra
from .logic import DAYS, DAY_COUNT, CalendarError

log = logging.getLogger(__name__)

BOARD_FILENAME = "advent-shelf.png"
CALENDAR_COLOUR = 0xB81C26
GOLD_COLOUR = 0xF6C446
# What a claimed present looks like on the shelf, by the first reward kind it held.
# There is no potion box art yet, so potions show the sparkling snow box.
CONTENT_FOR_KIND = {"snowflakes": "snow", "pet_xp_potion": "snow"}
# Crates at or above this tier show the gold box on the shelf.
GOLD_CRATES = {"crate:legendary", "crate:divine", "crate:fortune"}


def _content_for(day: int, choice: int) -> str:
    """Opened-box art for a claimed day, from the option the player picked."""
    options = DAYS[day]
    kind = options[choice if 0 <= choice < len(options) else 0].rewards[0][0]
    if kind in GOLD_CRATES:
        return "gold"
    if kind.startswith("crate:"):
        return "crate"
    return CONTENT_FOR_KIND.get(kind, "gold")


def _countdown(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    return f"{hours}h {minutes:02d}m"


class ChoiceButton(discord.ui.Button):
    def __init__(self, day: int, index: int, label: str):
        super().__init__(label=label[:80], style=discord.ButtonStyle.secondary, emoji="🎁")
        self.day = day
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasCalendar")
        if cog is None:
            return await interaction.response.send_message("The calendar is closed.", ephemeral=True)
        await cog.claim_choice(interaction, self.day, self.index, self.view.owner_id)


class OwnedView(discord.ui.View):
    """A personal board: it acts for `owner_id`, and only the accounts in `allowed` can press it."""

    def __init__(self, owner_id: int, allowed: frozenset):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.allowed = allowed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        problem = owner_check(interaction, self.allowed, "calendar", "$cal")
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return False
        return True


class ChoiceView(OwnedView):
    def __init__(self, day: int, owner_id: int, allowed: frozenset):
        super().__init__(owner_id, allowed)
        for index, option in enumerate(DAYS[day]):
            self.add_item(ChoiceButton(day, index, option.label))


def button_label(open_now: list, today: int, seconds: int) -> str:
    """Says what the button will do: which day it opens, or how long until the next one."""
    if open_now:
        waiting = len(open_now) - 1
        return f"Open Day {open_now[0]}" + (f" ({waiting} more waiting)" if waiting else "")
    if today < 1:
        return "Opens 1 December"
    if today >= DAY_COUNT:
        return "Every gift is open"
    return f"Next gift in {_countdown(seconds)}"


class OpenNextButton(discord.ui.Button):
    def __init__(self, label: str, disabled: bool):
        super().__init__(
            label=label,
            emoji="⏳" if disabled else "🎁",
            style=discord.ButtonStyle.secondary if disabled else discord.ButtonStyle.success,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasCalendar")
        if cog is None:
            return await interaction.response.send_message("The calendar is closed.", ephemeral=True)
        await cog.open_next(interaction, self.view.owner_id, self.view.allowed)


class CalendarView(OwnedView):
    def __init__(self, label: str, nothing_to_open: bool, owner_id: int, allowed: frozenset):
        super().__init__(owner_id, allowed)
        self.add_item(OpenNextButton(label, disabled=nothing_to_open))


class ChristmasCalendar(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # user_id -> {day: option index}. Loaded from christmas_calendar_claims, which is the record.
        self.claims: dict[int, dict[int, int]] = {}
        # Test mode only: the day the calendar pretends it is. None uses the real date.
        self.sim_day: Optional[int] = None
        # Test mode only: what would have been granted. Nothing is really granted.
        self.grant_log: list = []
        # Players who already received the full-calendar bonus (saved as day 0).
        self.bonus_given: set[int] = set()
        # user_id -> {day: surprise or None}, saved with each claim; and each player's coal.
        self.extras: dict[int, dict[int, str | None]] = {}
        self.coal: dict[int, int] = {}
        self.rng = random.Random()

    async def cog_load(self):
        """Loads every saved claim, so a restart never forgets a day or pays it out twice."""
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            log.warning("Christmas calendar: no database pool, claims are kept in memory only")
            return
        await store.create_tables(pool)
        for row in await store.load_claims(pool):
            if row["day"] == 0:
                self.bonus_given.add(row["user_id"])
            else:
                self.claims.setdefault(row["user_id"], {})[row["day"]] = row["choice"]
                self.extras.setdefault(row["user_id"], {})[row["day"]] = row["extra"]
        for row in await store.load_coal(pool):
            self.coal[row["user_id"]] = row["coal"]
        log.info("Christmas calendar: loaded claims for %s players", len(self.claims))

    # ---- coal and golden presents ---------------------------------------------

    def golden_counts(self) -> dict:
        """user_id -> golden presents found, for the leaderboard."""
        counts = {}
        for user_id, days in self.extras.items():
            found = sum(1 for extra in days.values() if is_golden(extra))
            if found:
                counts[user_id] = found
        return counts

    async def give_coal(self, user_id: int, amount: int) -> int:
        """Adds coal (GM gifts). Returns the new balance."""
        if not common.TEST_MODE and getattr(self.bot, "pool", None) is not None:
            async with self.bot.pool.acquire() as conn:
                async with conn.transaction():
                    self.coal[user_id] = await store.add_coal(conn, user_id, amount)
        else:
            self.coal[user_id] = self.coal.get(user_id, 0) + amount
        return self.coal[user_id]

    # ---- state -------------------------------------------------------------

    def _today(self) -> int:
        if common.TEST_MODE and self.sim_day is not None:
            return self.sim_day
        return logic.current_day(datetime.now(timezone.utc))

    def _snapshot(self, user_id: int):
        today = self._today()
        claimed = set(self.claims.get(user_id, {}))
        return today, claimed

    def _board(self, user_id: int, allowed: frozenset | None = None):
        """The player's shelf. `allowed` is who may press it; by default only the player."""
        allowed = allowed or frozenset({user_id})
        today, claimed = self._snapshot(user_id)
        picks = self.claims.get(user_id, {})
        surprises = self.extras.get(user_id, {})
        open_now = logic.claimable_days(today, claimed)
        seconds = logic.seconds_until_next_unlock(datetime.now(timezone.utc))
        if today >= DAY_COUNT:
            status = "Every present is open. Thank you for celebrating with us."
        elif today < 1:
            status = "The calendar opens 1 December (UTC)."
        else:
            status = f"Day {today} of {DAY_COUNT} is unlocked. Next present in **{_countdown(seconds)}** (00:00 UTC)."
        eligible = list(logic.eligible_days())
        opened = sum(1 for day in eligible if day in claimed)
        bonus = logic.COMPLETION_BONUS
        if user_id in self.bonus_given:
            bonus_status = f"🏅 **{bonus.label}** earned. Thank you for opening every gift!"
        else:
            bonus_text = ", ".join(reward_line(kind, amount) for kind, amount in bonus.rewards)
            bonus_status = f"🏅 Open all {len(eligible)} gifts for the **{bonus.label}**: {bonus_text}."
        golden = self.golden_counts().get(user_id, 0)
        description = (
            f"{status}\n\n"
            f"Presents ready for you: **{len(open_now)}**. Opened so far: **{opened} / {len(eligible)}**.\n"
            "Everyone gets the same gifts, and every present hits Krampus for your team. Presents with a gold "
            "rosette let you pick one of two. Some turn out **golden** (a Fortune, Divine or Legendary crate, "
            "or a Krampus shard), and some come with **coal** for the shop.\n"
            f"✨ Golden found: **{golden}** · 🪨 Coal: **{self.coal.get(user_id, 0)}**\n"
            f"{bonus_status}"
        )
        if logic.LAUNCH_DAY > 1:
            description += f"\nThe calendar opened on day {logic.LAUNCH_DAY}, so earlier days are closed for everyone."
        if common.TEST_MODE:
            description += f"\n\n🧪 **Test mode.** Nothing is granted. Simulated day: {today}."
        embed = discord.Embed(title="🎄 Advent Shelf", description=description, colour=CALENDAR_COLOUR)
        embed.set_image(url=f"attachment://{BOARD_FILENAME}")
        cells = []
        for day in range(1, DAY_COUNT + 1):
            state = logic.day_state(day, today, claimed)
            cell = {"pick": len(DAYS[day]) > 1, "hero": day == DAY_COUNT}
            if state == "claimed":
                cell.update(state="open", contents=_content_for(day, picks.get(day, 0)), golden=is_golden(surprises.get(day)))
            elif state == "ready":
                cell.update(state="closed", glow="today" if day == today else "catchup")
            else:
                cell.update(state=state)  # "locked" or "missed"
            cells.append(cell)
        header = f"Advent: Day {today} of {DAY_COUNT}"
        file = discord.File(io.BytesIO(render_shelf(cells, header, tags=True)), filename=BOARD_FILENAME)
        view = CalendarView(button_label(open_now, today, seconds), not open_now, user_id, allowed)
        return embed, file, view

    async def _record_claim(self, user_id: int, day: int, index: int, *, source: str = "player", check: bool = True):
        """Claims a day and grants it. Returns (rewards, bonus rewards or None, surprise or None).

        Live, the claim row and the rewards are written in one transaction, and the row's primary key
        stops a second claim of the same day, even from a double press. `check=False` skips the
        "is this day open" rule, for GM gifts. Raises CalendarError, or store.NoCharacter.
        """
        if day not in DAYS:
            raise CalendarError("That day is not on the calendar.")
        options = DAYS[day]
        if not 0 <= index < len(options):
            raise CalendarError("Pick one of the options on that day.")
        user_claims = self.claims.get(user_id, {})
        if day in user_claims:
            raise CalendarError(f"Day {day} is already opened.")
        if check and day not in logic.claimable_days(self._today(), set(user_claims)):
            raise CalendarError(f"Day {day} is not open yet.")
        rewards = options[index].rewards
        extra = roll_extra(self.rng)
        extra_rewards = EXTRAS[extra].rewards if extra else ()
        bonus = logic.COMPLETION_BONUS.rewards if logic.bonus_due(set(user_claims) | {day}, user_id in self.bonus_given) else None
        coal_left = None
        if common.TEST_MODE:
            self.grant_log.append((user_id, rewards + extra_rewards))
            if bonus:
                self.grant_log.append((user_id, bonus))
        else:
            async with self.bot.pool.acquire() as conn:
                async with conn.transaction():
                    saved = await conn.fetchval(
                        "INSERT INTO christmas_calendar_claims (user_id, day, choice, source, extra) VALUES ($1, $2, $3, $4, $5) "
                        "ON CONFLICT (user_id, day) DO NOTHING RETURNING day;",
                        user_id, day, index, source, extra,
                    )
                    if saved is None:
                        raise CalendarError(f"Day {day} is already opened.")
                    await store.grant_all(conn, user_id, rewards + extra_rewards)
                    if extra == "coal":
                        coal_left = await store.add_coal(conn, user_id, 1)
                    if bonus:
                        got_bonus = await conn.fetchval(
                            "INSERT INTO christmas_calendar_claims (user_id, day, choice, source) VALUES ($1, 0, 0, $2) "
                            "ON CONFLICT (user_id, day) DO NOTHING RETURNING day;",
                            user_id, source,
                        )
                        if got_bonus is None:
                            bonus = None
                        else:
                            await store.grant_all(conn, user_id, bonus)
            log.info("Christmas calendar: %s claimed day %s option %s, surprise %s (%s)", user_id, day, index, extra, source)
        self.claims.setdefault(user_id, {})[day] = index
        self.extras.setdefault(user_id, {})[day] = extra
        if extra == "coal":
            self.coal[user_id] = coal_left if coal_left is not None else self.coal.get(user_id, 0) + 1
        if extra == "krampus_shard":
            boss = self.bot.get_cog("ChristmasBoss") if self.bot is not None else None
            if boss is not None:
                boss.add_shard(user_id)
        if bonus:
            self.bonus_given.add(user_id)
        return rewards, bonus, extra

    # ---- interactions -----------------------------------------------------

    # The views check who pressed (owner_check). These act for the board's owner, who may be an
    # alt played by their main through `$alt`.

    async def open_next(self, interaction: discord.Interaction, owner_id: int, allowed: frozenset):
        today, claimed = self._snapshot(owner_id)
        open_now = logic.claimable_days(today, claimed)
        if not open_now:
            return await interaction.response.send_message("Nothing to open right now.", ephemeral=True)
        if not claimed:
            # A player's first open hands out every single-gift day they missed, today included, at
            # once. Pick days stay on the shelf so the player still chooses.
            backlog = [day for day in open_now if len(DAYS[day]) == 1]
            if len(backlog) > 1:
                return await self._claim_backlog(interaction, owner_id, backlog, allowed)
        day = open_now[0]
        if len(DAYS[day]) > 1:
            return await interaction.response.send_message(
                f"Day {day} has two gifts. Pick one. You can only take one.",
                view=ChoiceView(day, owner_id, allowed),
                ephemeral=True,
            )
        await self._claim_and_reply(interaction, owner_id, day, 0, from_board=True, allowed=allowed)

    async def _claim_backlog(self, interaction: discord.Interaction, user_id: int, days: list, allowed: frozenset):
        """Opens several days in one press. Each day is its own claim (and its own transaction), so a
        failure part-way keeps the days already opened and leaves the rest on the shelf."""
        opened, totals, surprises, bonus = [], {}, [], None
        for day in days:
            try:
                rewards, day_bonus, extra = await self._record_claim(user_id, day, 0)
            except CalendarError:
                continue  # opened by a double press a moment ago
            except store.NoCharacter:
                if not opened:
                    return await interaction.response.send_message(store.NO_CHARACTER, ephemeral=True)
                break
            except Exception:
                log.exception("Christmas calendar: catch-up claim failed for %s day %s", user_id, day)
                break
            opened.append(day)
            for kind, amount in rewards + (EXTRAS[extra].rewards if extra else ()):
                totals[kind] = totals.get(kind, 0) + amount
            if extra == "coal":
                totals["coal"] = totals.get("coal", 0) + 1
            elif is_golden(extra):
                inside = "a **Krampus shard** (+20% finale strikes)" if extra == "krampus_shard" else ", ".join(
                    reward_line(kind, amount) for kind, amount in EXTRAS[extra].rewards)
                surprises.append(f"✨ Day {day} was golden: {inside}")
            bonus = bonus or day_bonus
        if not opened:
            return await interaction.response.send_message("Nothing to open right now.", ephemeral=True)

        boss_note = ""
        boss = self.bot.get_cog("ChristmasBoss")
        if boss is not None:
            boss_note = await boss.hit_note(user_id, CALENDAR_DAMAGE * len(opened))
        lines = "\n".join(
            f"🪨 **{amount}** coal" if kind == "coal" else reward_line(kind, amount) for kind, amount in totals.items()
        )
        waiting = [day for day in logic.claimable_days(*self._snapshot(user_id)) if day not in opened]
        waiting_note = ""
        if waiting:
            which = f"Day {waiting[0]} has" if len(waiting) == 1 else "Days " + ", ".join(map(str, waiting)) + " have"
            waiting_note = f"\n\n🎀 {which} a pick between two gifts. Press **Open** again to choose."
        bonus_note = ""
        if bonus:
            bonus_lines = "\n".join(reward_line(kind, amount) for kind, amount in bonus)
            bonus_note = f"\n\n🏅 **{logic.COMPLETION_BONUS.label}!**\n{bonus_lines}"
        note = "\n\n🧪 Test mode: nothing was granted." if common.TEST_MODE else ""
        span = f"Day {opened[0]}" if len(opened) == 1 else f"Days {opened[0]}–{opened[-1]}"
        golden_lines = ("\n\n" + "\n".join(surprises)) if surprises else ""
        embed = discord.Embed(
            title=f"🎁 Welcome! You opened {len(opened)} presents",
            description=(
                f"Everything you missed so far ({span}) is yours:\n{lines}"
                f"{golden_lines}{boss_note}{waiting_note}{bonus_note}{note}"
            )[:4000],
            colour=GOLD_COLOUR if surprises else CALENDAR_COLOUR,
        )
        board_embed, board_file, board_view = self._board(user_id, allowed)
        await interaction.response.edit_message(embed=board_embed, attachments=[board_file], view=board_view)
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def claim_choice(self, interaction: discord.Interaction, day: int, index: int, owner_id: int):
        await self._claim_and_reply(interaction, owner_id, day, index, from_board=False)

    async def _claim_and_reply(
        self,
        interaction: discord.Interaction,
        user_id: int,
        day: int,
        index: int,
        from_board: bool,
        allowed: frozenset | None = None,
    ):
        """Claims a day. From the board, the board refreshes and the gift arrives as a new message.
        From a two-option prompt, the prompt turns into the gift so it cannot be clicked twice."""
        try:
            rewards, bonus, extra = await self._record_claim(user_id, day, index)
        except CalendarError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        except store.NoCharacter:
            return await interaction.response.send_message(store.NO_CHARACTER, ephemeral=True)
        note = "🧪 Test mode: nothing was granted." if common.TEST_MODE else ""

        boss_note = ""
        boss = self.bot.get_cog("ChristmasBoss")
        if boss is not None:
            boss_note = await boss.hit_note(user_id, CALENDAR_DAMAGE)

        lines = "\n".join(reward_line(kind, amount) for kind, amount in rewards)
        bonus_note = ""
        if bonus:
            bonus_lines = "\n".join(reward_line(kind, amount) for kind, amount in bonus)
            bonus_note = f"\n\n🏅 **{logic.COMPLETION_BONUS.label}!** You opened every gift on the shelf.\n{bonus_lines}"
        surprise = ""
        if extra:
            surprise = "\n\n" + EXTRAS[extra].text
            if extra == "coal":
                surprise += f" You have **{self.coal.get(user_id, 0)}** coal."
            elif extra == "krampus_shard":
                boss_cog = self.bot.get_cog("ChristmasBoss")
                shards = boss_cog.state.shards.get(user_id, 0) if boss_cog is not None else 0
                surprise += f" You hold **{shards}**."
        golden = is_golden(extra)
        embed = discord.Embed(
            title=f"✨ Day {day} opened: a golden present! ✨" if golden else f"🎁 Day {day} opened",
            description=f"**{DAYS[day][index].label}**\n{lines}{surprise}{boss_note}{bonus_note}" + (f"\n\n{note}" if note else ""),
            colour=GOLD_COLOUR if golden else CALENDAR_COLOUR,
        )
        files = []
        shown = extra if golden and extra != "krampus_shard" else (rewards[0][0] if rewards else None)
        icon = icon_file(shown) if shown else None
        if icon is not None:
            embed.set_thumbnail(url=f"attachment://{icon[1]}")
            files.append(discord.File(icon[0], filename=icon[1]))
        if from_board:
            board_embed, board_file, board_view = self._board(user_id, allowed)
            await interaction.response.edit_message(embed=board_embed, attachments=[board_file], view=board_view)
            await interaction.followup.send(embed=embed, files=files, ephemeral=True)
        else:
            await interaction.response.edit_message(content=None, embed=embed, attachments=files, view=None)

    # ---- commands ---------------------------------------------------------

    @commands.hybrid_command(name="calendar", aliases=["cal", "advent"], description="Open your advent shelf")
    async def calendar(self, ctx):
        """Open your advent shelf: one present a day, the same gifts for everyone, plus surprises."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text(), ephemeral=True)
        # Prefix commands cannot be ephemeral, so the board is public; only its owner can press it.
        embed, file, view = self._board(ctx.author.id, acting_ids(ctx))
        await ctx.send(embed=embed, file=file, view=view, ephemeral=True)

    @commands.hybrid_command(name="calendarreset", description="[Test] Reset your own calendar claims")
    async def calendar_reset(self, ctx):
        """[Test] Clear your own claims so you can open the calendar again."""
        if not common.TEST_MODE:
            return await ctx.send("Resets are only for test mode.", ephemeral=True)
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text(), ephemeral=True)
        logic.reset_user(self.claims, ctx.author.id)
        self.extras.pop(ctx.author.id, None)
        self.bonus_given.discard(ctx.author.id)
        await ctx.send("Your calendar is reset. Run `calendar` to open it again.", ephemeral=True)

    @commands.command(name="calendarday")
    @is_gm()
    async def calendar_day(self, ctx, day: Optional[int] = None):
        """[GM test] Pretend it is a given day (1-25). No number returns to the real date."""
        if not common.TEST_MODE:
            return await ctx.send("Simulated days are only for test mode.")
        if day is not None and not 0 <= day <= DAY_COUNT:
            return await ctx.send(f"Pick a day from 0 to {DAY_COUNT}, or leave it blank for the real date.")
        self.sim_day = day
        label = "the real date" if day is None else f"day {day}"
        await ctx.send(f"The test calendar now treats it as {label}.")

    @commands.command(name="calendargrants")
    @is_gm()
    async def calendar_grants(self, ctx):
        """[GM test] Show what test mode would have granted, latest first."""
        if not self.grant_log:
            return await ctx.send("Nothing has been opened in test mode yet.")
        lines = [
            f"<@{user_id}>: " + ", ".join(reward_line(kind, amount) for kind, amount in rewards)
            for user_id, rewards in self.grant_log[-15:]
        ]
        await ctx.send("\n".join(reversed(lines))[:1900], allowed_mentions=discord.AllowedMentions.none())
