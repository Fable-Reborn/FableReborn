"""Krampus: a boss that wears down over the season, then fights the two teams in a finale.

Part of the christmasevent cog. Test mode grants nothing and logs what would be granted.
"""

import io
import logging
import random
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands

from utils.checks import is_gm

from ..common import PLAY_CHANNEL_ID, TEST_MODE, can_play, denied_text
from . import logic
from .art import render_boss
from .logic import BossError, BossState, TEAM_NAMES

log = logging.getLogger(__name__)

BOARD_FILENAME = "krampus.png"
PHASE_TEXT = {
    "ticking": "Krampus is growing stronger. Open presents and calendar gifts to wear him down.",
    "vulnerable": "He is weakened. The finale starts when a GM calls it. Damage now still counts for your team.",
    "final": "The finale is live. Press **Strike** to hit him. Krampus shards from golden presents make your strikes harder.",
    "defeated": "Krampus is defeated. Loot goes to the winning team first.",
}
PHASE_COLOUR = {
    "ticking": 0x7A1F24,
    "vulnerable": 0xF6C446,
    "final": 0xE4572E,
    "defeated": 0x3FA35B,
}


TEAM_EMOJI = {"Snow Elves": "❄️", "Gingerbread Guard": "🍪"}
MEDALS = ("🥇", "🥈", "🥉")
TOP_COUNT = 10
SIDE_COUNT = 3


def _place(index: int) -> str:
    return MEDALS[index] if index < len(MEDALS) else f"**{index + 1}.**"


class StrikeButton(discord.ui.Button):
    def __init__(self, disabled: bool = False):
        super().__init__(label="Strike", emoji="⚔️", style=discord.ButtonStyle.danger, disabled=disabled, custom_id="krampus:strike")

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasBoss")
        if cog is None:
            return await interaction.response.send_message("The finale is closed.", ephemeral=True)
        await cog.strike(interaction)


class BossView(discord.ui.View):
    def __init__(self, phase: str):
        super().__init__(timeout=None)
        self.add_item(StrikeButton(disabled=phase != "final"))


class ChristmasBoss(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.state = BossState()
        self.rng = random.Random()
        self.sim_day_offset = 0  # test mode: `krampus nextday` moves the clock forward one day
        self.grant_log: list = []

    # ---- helpers ----------------------------------------------------------

    def _day(self) -> int:
        today = datetime.now(timezone.utc).date().toordinal()
        return today + self.sim_day_offset

    def _team_counts(self) -> dict:
        return {name: sum(1 for team in self.state.teams.values() if team == name) for name in TEAM_NAMES}

    def _embed(self) -> tuple:
        state = self.state
        embed = discord.Embed(
            title="🎅 Krampus",
            description=PHASE_TEXT[state.phase],
            colour=PHASE_COLOUR[state.phase],
        )
        if TEST_MODE:
            embed.set_footer(text="Test mode: nothing is granted.")
        embed.set_image(url=f"attachment://{BOARD_FILENAME}")
        png = render_boss(
            state.hp,
            state.phase,
            state.team_damage,
            team_counts=self._team_counts(),
            final_damage=state.final_damage,
        )
        return embed, discord.File(io.BytesIO(png), filename=BOARD_FILENAME)

    def leaderboard_embed(self, viewer_id: int) -> discord.Embed:
        """Short lines, one player per line, so it reads well on a phone. Tags do not ping inside embeds."""
        state = self.state
        finale = state.phase in ("final", "defeated")
        scores = state.player_final_damage if finale else logic.season_damage(state)
        ranked = logic.ranking(scores)
        team_totals = state.final_damage if finale else state.team_damage
        counts = self._team_counts()

        lines = []
        totals = {name: team_totals.get(name, 0) for name in TEAM_NAMES}
        # The crown goes to the team in front. A tie, including 0-0, has no crown.
        ahead = max(totals, key=totals.get) if len(set(totals.values())) > 1 else None
        for name in TEAM_NAMES:
            crown = " 👑" if name == ahead else ""
            lines.append(
                f"{TEAM_EMOJI[name]} **{name}**{crown}\n"
                f"└ {team_totals.get(name, 0):,} dmg · {counts[name]} player{'s' if counts[name] != 1 else ''}"
            )
        lines.append("")
        lines.append("**Top damage in the finale**" if finale else "**Top damage this season**")
        if not ranked:
            lines.append("No damage yet. Open a present or a calendar gift to get on the board!")
        for index, (user_id, score) in enumerate(ranked[:TOP_COUNT]):
            team = TEAM_EMOJI.get(state.teams.get(user_id), "")
            lines.append(f"{_place(index)} <@{user_id}> {team} · **{score:,}**")
        position = next((index for index, (user_id, _score) in enumerate(ranked) if user_id == viewer_id), None)
        if position is not None and position >= TOP_COUNT:
            lines.append(f"\nYou: **#{position + 1}** · {ranked[position][1]:,} dmg")

        embed = discord.Embed(title="🏆 Krampus Leaderboard", description="\n".join(lines), colour=PHASE_COLOUR[state.phase])
        presents = self.bot.get_cog("ChristmasPresents")
        if presents is not None:
            for title, counter, unit in (
                ("🎁 Most presents opened", presents.opened_count, "opened"),
                ("✨ Golden presents found", presents.golden_count, "found"),
            ):
                top = logic.ranking(counter)[:SIDE_COUNT]
                if top:
                    value = "\n".join(f"{_place(i)} <@{user_id}> · **{count}** {unit}" for i, (user_id, count) in enumerate(top))
                    embed.add_field(name=title, value=value, inline=False)
        footer = "Season damage is capped at 300 per player per day."
        if finale:
            footer = "The team with the most finale damage wins first loot."
        if TEST_MODE:
            footer += " Test mode: nothing is granted."
        embed.set_footer(text=footer)
        return embed

    def _grant(self, user_id: int, reward: str) -> None:
        if TEST_MODE:
            self.grant_log.append((user_id, reward))
            return
        # TODO: wire to the economy (pet, crate) before this ships.
        log.warning("Boss grant not wired yet for %s: %s", user_id, reward)

    def _grant_rewards(self) -> dict:
        rewards = logic.rewards_for(self.state)
        for user_id in rewards["pet"]:
            self._grant(user_id, "Krampus pet")
        for user_id in rewards["devoted"]:
            self._grant(user_id, "Devoted helper crate")
        return rewards

    # ---- hooks for the rest of the event -----------------------------------

    def record_action(self, user_id: int, amount: int) -> int:
        """Called when a player acts. Returns the damage counted for their team, 0 if none."""
        if self.state.phase not in ("ticking", "vulnerable"):
            return 0
        logic.ensure_team(self.state, user_id)
        try:
            return logic.apply_damage(self.state, user_id, amount, self._day())
        except BossError:
            return 0

    def add_shard(self, user_id: int) -> int:
        """Called when a golden present holds a Krampus shard. Returns the player's shard count."""
        return logic.add_shard(self.state, user_id)

    # ---- interactions -----------------------------------------------------

    async def strike(self, interaction: discord.Interaction):
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        if self.state.phase == "final":
            # Players who never acted during the season join the smaller team when they first strike.
            logic.ensure_team(self.state, interaction.user.id)
        try:
            damage = logic.strike(self.state, interaction.user.id, time.time(), self.rng)
        except BossError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)

        if self.state.phase == "defeated":
            rewards = self._grant_rewards()
            winner = rewards["winner"] or "No team (tie)"
            embed, file = self._embed()
            await interaction.response.edit_message(embed=embed, attachments=[file], view=BossView("defeated"))
            await interaction.channel.send(
                f"🎉 **Krampus is defeated!** {interaction.user.mention} landed the final blow. "
                f"**{winner}** takes first loot. "
                f"{len(rewards['pet'])} players get the Krampus pet. "
                f"{len(rewards['devoted'])} devoted players get a bonus crate.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        embed, file = self._embed()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=BossView("final"))
        bonus = logic.shard_bonus(self.state, interaction.user.id)
        bonus_note = f" Your shards added {int(bonus * 100)}%." if bonus else ""
        team = self.state.teams[interaction.user.id]
        await interaction.followup.send(
            f"You struck Krampus for **{damage}** damage for **{team}**.{bonus_note}", ephemeral=True
        )

    # ---- commands ---------------------------------------------------------

    @commands.group(name="krampus", invoke_without_command=True)
    @commands.guild_only()
    async def krampus(self, ctx):
        """Show Krampus's health and phase."""
        embed, file = self._embed()
        await ctx.send(embed=embed, file=file)

    @krampus.command(name="top", aliases=["leaderboard", "lb"])
    async def krampus_top(self, ctx):
        """The event leaderboard: team totals, top damage dealers, and the present hunters."""
        await ctx.send(embed=self.leaderboard_embed(ctx.author.id), allowed_mentions=discord.AllowedMentions.none())

    @krampus.command(name="assign")
    @is_gm()
    async def krampus_assign(self, ctx, *members: discord.Member):
        """[GM] Snake-draft the listed players into two teams. List them most active first."""
        if len(members) < 2:
            return await ctx.send("Give at least two players, most active first.")
        if self.state.phase in ("final", "defeated"):
            return await ctx.send("The finale has started, so teams cannot change.")
        drafted = logic.assign(self.state, [member.id for member in members])
        lines = [f"{member.display_name} → {drafted[member.id]}" for member in members]
        await ctx.send("Teams assigned:\n" + "\n".join(lines)[:1800], allowed_mentions=discord.AllowedMentions.none())

    @krampus.command(name="damage")
    @is_gm()
    async def krampus_damage(self, ctx, amount: int, member: discord.Member):
        """[GM] Add damage from a player, up to their daily cap. Unassigned players join the smaller team."""
        if self.state.phase not in ("ticking", "vulnerable"):
            return await ctx.send("Season damage is closed. During the finale, players strike instead.")
        team = logic.ensure_team(self.state, member.id)
        try:
            counted = logic.apply_damage(self.state, member.id, amount, self._day())
        except BossError as error:
            return await ctx.send(str(error))
        note = "" if counted == amount else f" (capped: {amount} asked, {counted} counted)"
        vulnerable = " Krampus is vulnerable!" if self.state.phase == "vulnerable" else ""
        await ctx.send(
            f"{member.display_name} ({team}) dealt {counted} damage{note}. Krampus has {self.state.hp:,} HP left.{vulnerable}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @krampus.command(name="finale")
    @is_gm()
    async def krampus_finale(self, ctx):
        """[GM] Start the final fight in the event channel. Only works once Krampus is vulnerable."""
        if ctx.channel.id != PLAY_CHANNEL_ID:
            return await ctx.send(f"Start the finale in <#{PLAY_CHANNEL_ID}>, where players can strike.")
        try:
            logic.start_finale(self.state)
        except BossError as error:
            return await ctx.send(str(error))
        embed, file = self._embed()
        await ctx.send(embed=embed, file=file, view=BossView("final"))

    @krampus.command(name="rewards")
    @is_gm()
    async def krampus_rewards(self, ctx):
        """[GM] Show who would get what right now."""
        rewards = logic.rewards_for(self.state)
        winner = rewards["winner"] or "No winner yet"
        await ctx.send(
            f"Winner: {winner}\nPet: {len(rewards['pet'])} players\nDevoted: {len(rewards['devoted'])} players",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @krampus.command(name="nextday")
    @is_gm()
    async def krampus_nextday(self, ctx):
        """[GM test] Move the clock forward one day so the daily cap resets."""
        if not TEST_MODE:
            return await ctx.send("Only available in test mode.")
        self.sim_day_offset += 1
        await ctx.send("Test clock moved forward. Daily caps are fresh.")

    @krampus.command(name="weaken")
    @is_gm()
    async def krampus_weaken(self, ctx):
        """[GM test] Drop Krampus straight to his weak point so the finale can be tested."""
        if not TEST_MODE:
            return await ctx.send("Only available in test mode.")
        if self.state.phase != "ticking":
            return await ctx.send("Krampus is already past the season phase.")
        self.state.hp = logic.VULNERABLE_HP
        self.state.phase = "vulnerable"
        await ctx.send(f"Krampus is worn down to {logic.VULNERABLE_HP:,} HP and vulnerable. Run `krampus finale` to start the fight.")

    @krampus.command(name="reset")
    @is_gm()
    async def krampus_reset(self, ctx):
        """[GM test] Start Krampus over. Clears all damage, teams, shards, and the test grant log."""
        if not TEST_MODE:
            return await ctx.send("Only available in test mode.")
        self.state = BossState()
        self.sim_day_offset = 0
        self.grant_log.clear()
        await ctx.send("Krampus is reset to full health.")
