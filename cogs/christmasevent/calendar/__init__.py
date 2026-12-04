"""Advent calendar on the holiday shelf: 25 presents, the same gifts for everyone, unlocked at 00:00 UTC.

Part of the christmasevent cog. Claiming a day also counts as damage against Krampus.
"""

import io
import logging
from datetime import datetime, timezone
from typing import Optional

import discord
from discord.ext import commands

from utils.checks import is_gm

from .. import common
from ..common import CALENDAR_DAMAGE, can_play, denied_text, icon_file, reward_line
from ..shelf import render_shelf
from . import logic
from .logic import DAYS, DAY_COUNT, CalendarError

log = logging.getLogger(__name__)

BOARD_FILENAME = "advent-shelf.png"
CALENDAR_COLOUR = 0xB81C26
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
        await cog.claim_choice(interaction, self.day, self.index)


class ChoiceView(discord.ui.View):
    def __init__(self, day: int):
        super().__init__(timeout=600)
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
        await cog.open_next(interaction)


class CalendarView(discord.ui.View):
    def __init__(self, label: str, nothing_to_open: bool):
        super().__init__(timeout=600)
        self.add_item(OpenNextButton(label, disabled=nothing_to_open))


class ChristmasCalendar(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # user_id -> {day: option index}. In memory only.
        self.claims: dict[int, dict[int, int]] = {}
        # Test mode only: the day the calendar pretends it is. None uses the real date.
        self.sim_day: Optional[int] = None
        # Test mode only: what would have been granted. Nothing is really granted.
        self.grant_log: list = []
        # Players who already received the full-calendar bonus. In memory only.
        self.bonus_given: set[int] = set()

    # ---- state -------------------------------------------------------------

    def _today(self) -> int:
        if common.TEST_MODE and self.sim_day is not None:
            return self.sim_day
        return logic.current_day(datetime.now(timezone.utc))

    def _snapshot(self, user_id: int):
        today = self._today()
        claimed = set(self.claims.get(user_id, {}))
        return today, claimed

    def _board(self, user_id: int):
        today, claimed = self._snapshot(user_id)
        picks = self.claims.get(user_id, {})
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
        description = (
            f"{status}\n\n"
            f"Presents ready for you: **{len(open_now)}**. Opened so far: **{opened} / {len(eligible)}**.\n"
            "Everyone gets the same gifts. Presents with a gold rosette let you pick one of two.\n"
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
                cell.update(state="open", contents=_content_for(day, picks.get(day, 0)))
            elif state == "ready":
                cell.update(state="closed", glow="today" if day == today else "catchup")
            else:
                cell.update(state=state)  # "locked" or "missed"
            cells.append(cell)
        header = f"Advent: Day {today} of {DAY_COUNT}"
        file = discord.File(io.BytesIO(render_shelf(cells, header, tags=True)), filename=BOARD_FILENAME)
        return embed, file, CalendarView(button_label(open_now, today, seconds), nothing_to_open=not open_now)

    def _grant(self, user_id: int, rewards) -> str:
        if common.TEST_MODE:
            self.grant_log.append((user_id, rewards))
            return "🧪 Test mode: nothing was granted."
        # TODO: wire to the economy (snowflakes, pet XP potions, crates) before this ships.
        log.warning("Calendar grant not wired yet for %s: %s", user_id, rewards)
        return ""

    # ---- interactions -----------------------------------------------------

    async def open_next(self, interaction: discord.Interaction):
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        user_id = interaction.user.id
        today, claimed = self._snapshot(user_id)
        open_now = logic.claimable_days(today, claimed)
        if not open_now:
            return await interaction.response.send_message("Nothing to open right now.", ephemeral=True)
        day = open_now[0]
        if len(DAYS[day]) > 1:
            return await interaction.response.send_message(
                f"Day {day} has two gifts. Pick one. You can only take one.",
                view=ChoiceView(day),
                ephemeral=True,
            )
        await self._claim_and_reply(interaction, user_id, day, 0, from_board=True)

    async def claim_choice(self, interaction: discord.Interaction, day: int, index: int):
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        await self._claim_and_reply(interaction, interaction.user.id, day, index, from_board=False)

    async def _claim_and_reply(self, interaction: discord.Interaction, user_id: int, day: int, index: int, from_board: bool):
        """Claims a day. From the board, the board refreshes and the gift arrives as a new message.
        From a two-option prompt, the prompt turns into the gift so it cannot be clicked twice."""
        today = self._today()
        try:
            rewards = logic.claim(self.claims, user_id, day, today, index)
        except CalendarError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        note = self._grant(user_id, rewards)

        boss_note = ""
        boss = self.bot.get_cog("ChristmasBoss")
        if boss is not None:
            counted = boss.record_action(user_id, CALENDAR_DAMAGE)
            if counted:
                boss_note = f"\n⚔️ Your present hit Krampus for **{counted}** damage."

        lines = "\n".join(reward_line(kind, amount) for kind, amount in rewards)
        bonus_note = ""
        if logic.bonus_due(set(self.claims.get(user_id, {})), user_id in self.bonus_given):
            self.bonus_given.add(user_id)
            bonus = logic.COMPLETION_BONUS
            self._grant(user_id, bonus.rewards)
            bonus_lines = "\n".join(reward_line(kind, amount) for kind, amount in bonus.rewards)
            bonus_note = f"\n\n🏅 **{bonus.label}!** You opened every gift on the shelf.\n{bonus_lines}"
        embed = discord.Embed(
            title=f"🎁 Day {day} opened",
            description=f"**{DAYS[day][index].label}**\n{lines}{boss_note}{bonus_note}" + (f"\n\n{note}" if note else ""),
            colour=CALENDAR_COLOUR,
        )
        files = []
        icon = icon_file(rewards[0][0]) if rewards else None
        if icon is not None:
            embed.set_thumbnail(url=f"attachment://{icon[1]}")
            files.append(discord.File(icon[0], filename=icon[1]))
        if from_board:
            board_embed, board_file, board_view = self._board(user_id)
            await interaction.response.edit_message(embed=board_embed, attachments=[board_file], view=board_view)
            await interaction.followup.send(embed=embed, files=files, ephemeral=True)
        else:
            await interaction.response.edit_message(content=None, embed=embed, attachments=files, view=None)

    # ---- commands ---------------------------------------------------------

    @commands.hybrid_command(name="calendar", aliases=["cal", "advent"], description="Open your advent calendar")
    async def calendar(self, ctx):
        """Open your advent calendar. Each present is the same for everyone."""
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text(), ephemeral=True)
        embed, file, view = self._board(ctx.author.id)
        await ctx.send(embed=embed, file=file, view=view, ephemeral=True)

    @commands.hybrid_command(name="calendarreset", description="[Test] Reset your own calendar claims")
    async def calendar_reset(self, ctx):
        """[Test] Clear your own claims so you can open the calendar again."""
        if not common.TEST_MODE:
            return await ctx.send("Resets are only for test mode.", ephemeral=True)
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text(), ephemeral=True)
        logic.reset_user(self.claims, ctx.author.id)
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
