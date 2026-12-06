"""Krampus: a boss that wears down over the season, then fights the two teams in a finale.

Part of the christmasevent cog. Test mode grants nothing and logs what would be granted.
"""

import asyncio
import io
import logging
import random
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

from utils.checks import is_gm

from .. import common, store
from ..common import can_play, ctx_can_play, denied_text
from . import logic
from .art import render_boss
from .logic import BossError, BossState, TEAM_NAMES

log = logging.getLogger(__name__)

BOARD_FILENAME = "krampus.png"
PHASE_TEXT = {
    "ticking": (
        "Krampus is growing stronger. Open presents and calendar gifts to wear him down. "
        "He grows tougher as more players keep coming back."
    ),
    "vulnerable": "He is weakened. The finale starts when a GM calls it. Damage now still counts for your team.",
    "final": (
        f"The finale is live for {logic.FINALE_MINUTES} minutes. Press **Strike** to hit him. "
        "Krampus shards from golden presents make your strikes harder."
    ),
    "defeated": "Krampus is defeated. Loot goes to the winning team first.",
    "escaped": "Time ran out and Krampus got away. The team that hit him hardest still wins.",
}
PHASE_COLOUR = {
    "ticking": 0x7A1F24,
    "vulnerable": 0xF6C446,
    "final": 0xE4572E,
    "defeated": 0x3FA35B,
    "escaped": 0x5B6B8C,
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
        self.finale_timer: asyncio.Task | None = None
        self.finale_message: discord.Message | None = None  # the finale board, updated by `$krampus strike`
        self.finale_channel_id: int | None = None
        self.dirty = False  # unsaved changes; the save loop writes them every 30 seconds

    # ---- saving ---------------------------------------------------------------
    # Krampus is saved to christmas_event_state every 30 seconds when something changed, and at once
    # when the finale starts or ends. A crash loses at most 30 seconds of season damage.

    async def cog_load(self):
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            log.warning("Krampus: no database pool, his state is kept in memory only")
            return
        await store.create_tables(pool)
        data = await store.load_state(pool, "krampus")
        if data:
            self.state = logic.from_dict(data["state"])
            self.finale_channel_id = data.get("finale_channel_id")
            log.info("Krampus: loaded (%s, %s HP, %s players)", self.state.phase, self.state.hp, len(self.state.teams))
        self.autosave.start()
        if self.state.phase == "final":
            # The bot restarted mid-finale: put the timer back.
            channel = self.bot.get_channel(self.finale_channel_id) if self.finale_channel_id else None
            self.finale_timer = asyncio.create_task(self._finale_countdown(channel))

    def cog_unload(self):
        if self.finale_timer is not None:
            self.finale_timer.cancel()
        if self.autosave.is_running():
            self.autosave.cancel()
        if self.dirty and getattr(self.bot, "pool", None) is not None:
            asyncio.create_task(self.save())

    async def save(self) -> None:
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return
        self.dirty = False
        data = {"state": logic.to_dict(self.state), "finale_channel_id": self.finale_channel_id}
        try:
            await store.save_state(pool, "krampus", data)
        except Exception:
            self.dirty = True
            log.exception("Krampus: save failed")

    @tasks.loop(seconds=30)
    async def autosave(self):
        if self.dirty:
            await self.save()

    async def _linked_team(self, user_id: int) -> str | None:
        """The team of this player's linked main or alt (alt_links), if they are already on one."""
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return None
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT main, alt FROM alt_links WHERE main = $1 OR alt = $1 LIMIT 1;", user_id)
        except Exception:
            log.warning("Krampus: alt link lookup failed", exc_info=True)
            return None
        if row is None:
            return None
        partner = row["alt"] if row["main"] == user_id else row["main"]
        return self.state.teams.get(partner)

    async def join(self, user_id: int) -> str:
        """Puts a player on a team if they have none: their linked account's team, else the weaker one."""
        if user_id in self.state.teams:
            return self.state.teams[user_id]
        team = logic.ensure_team(self.state, user_id, await self._linked_team(user_id))
        self.dirty = True
        return team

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
        if state.phase == "final":
            embed.add_field(name="Time left", value=f"Ends <t:{int(state.finale_ends)}:R>", inline=False)
        elif state.phase in ("ticking", "vulnerable"):
            regulars = logic.regulars(state)
            embed.add_field(
                name="Scaled to",
                value=f"{regulars} regular{'s' if regulars != 1 else ''} (players who hit him on {logic.REGULAR_DAYS}+ days)",
                inline=False,
            )
        if common.TEST_MODE:
            embed.set_footer(text="Test mode: nothing is granted.")
        embed.set_image(url=f"attachment://{BOARD_FILENAME}")
        png = render_boss(
            state.hp,
            state.phase,
            state.team_damage,
            team_counts=self._team_counts(),
            final_damage=state.final_damage,
            max_hp=state.max_hp,
            weak_hp=state.weak_hp,
        )
        return embed, discord.File(io.BytesIO(png), filename=BOARD_FILENAME)

    def leaderboard_embed(self, viewer_id: int) -> discord.Embed:
        """Short lines, one player per line, so it reads well on a phone. Tags do not ping inside embeds."""
        state = self.state
        finale = state.phase in ("final",) + logic.ENDED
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
        footer = f"Season damage is capped at {logic.DAILY_CAP} per player per day."
        if finale:
            footer = "The team with the most finale damage wins first loot."
        if common.TEST_MODE:
            footer += " Test mode: nothing is granted."
        embed.set_footer(text=footer)
        return embed

    async def _grant_rewards(self) -> dict:
        """Pays out the finale once. Players without a character are skipped."""
        rewards = logic.rewards_for(self.state)
        if self.state.rewards_granted:
            return rewards
        payouts: dict[int, list] = {}
        for user_id in rewards["pet"]:
            payouts.setdefault(user_id, []).append(logic.WINNER_REWARD)
        for user_id in rewards["devoted"]:
            payouts.setdefault(user_id, []).append(logic.DEVOTED_REWARD)
        for user_id, amount in rewards["snowflakes"].items():
            payouts.setdefault(user_id, []).append(("snowflakes", amount))
        # Mark it paid and save first: a crash part-way must never lead to paying twice.
        self.state.rewards_granted = True
        await self.save()
        pool = getattr(self.bot, "pool", None)
        if common.TEST_MODE or pool is None:
            for user_id, items in payouts.items():
                self.grant_log.append((user_id, items))
            return rewards
        skipped = 0
        async with pool.acquire() as conn:
            for user_id, items in payouts.items():
                try:
                    async with conn.transaction():
                        await store.grant_all(conn, user_id, items)
                except store.NoCharacter:
                    skipped += 1
                except Exception:
                    log.exception("Krampus: finale payout failed for %s: %s", user_id, items)
        log.info("Krampus: finale paid %s players (%s skipped, no character)", len(payouts) - skipped, skipped)
        return rewards

    def _ending_text(self, rewards: dict, opener: str) -> str:
        winner = rewards["winner"] or "No team (tie)"
        return (
            f"{opener} **{winner}** takes first loot. "
            f"{len(rewards['pet'])} players on the winning team get a Krampus egg. "
            f"{len(rewards['strikers'])} strikers get snowflakes. "
            f"{len(rewards['devoted'])} devoted players get a bonus crate."
        )

    async def _finale_countdown(self, channel) -> None:
        """Ends the finale when time runs out, if nobody felled him first."""
        try:
            await asyncio.sleep(max(0.0, self.state.finale_ends - time.time()))
        except asyncio.CancelledError:
            return
        if self.state.phase != "final":
            return
        logic.end_finale(self.state)
        rewards = await self._grant_rewards()
        if channel is None:
            return
        embed, file = self._embed()
        await channel.send(
            self._ending_text(rewards, "⏰ **Time is up and Krampus got away!**"),
            embed=embed,
            file=file,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- hooks for the rest of the event -----------------------------------

    def record_action(self, user_id: int, amount: int) -> int:
        """Called when a player acts. Returns the damage counted for their team, 0 if none.
        Prefer `await hit_note(...)`, which also puts a new player on their linked account's team."""
        if self.state.phase not in ("ticking", "vulnerable"):
            return 0
        logic.ensure_team(self.state, user_id)
        try:
            counted = logic.apply_damage(self.state, user_id, amount, self._day())
        except BossError:
            return 0
        self.dirty = True
        return counted

    async def hit_note(self, user_id: int, amount: int) -> str:
        """Records a player action and returns the lines for their reply: a welcome on the first
        one, then the damage counted. Empty if nothing counted."""
        joining = user_id not in self.state.teams
        if joining and self.state.phase in ("ticking", "vulnerable"):
            await self.join(user_id)
        counted = self.record_action(user_id, amount)
        note = ""
        team = self.state.teams.get(user_id)
        if joining and team is not None:
            note += (
                f"\n{TEAM_EMOJI[team]} You joined the **{team}**! "
                "Every gift you open now hits Krampus for your team. See the standings with `$krampus top`."
            )
        if counted:
            note += f"\n⚔️ Your present hit Krampus for **{counted}** damage."
        return note

    def add_shard(self, user_id: int) -> int:
        """Called when a golden present holds a Krampus shard. Returns the player's shard count."""
        self.dirty = True
        return logic.add_shard(self.state, user_id)

    # ---- interactions -----------------------------------------------------

    async def _strike(self, user_id: int) -> tuple:
        """One strike for `user_id`. Returns (error, damage); error is None on success."""
        if self.state.phase == "final" and user_id not in self.state.teams:
            # Players who never acted during the season join a team when they first strike.
            await self.join(user_id)
        try:
            damage = logic.strike(self.state, user_id, time.time(), self.rng)
        except BossError as error:
            return str(error), 0
        self.dirty = True
        return None, damage

    def _strike_note(self, user_id: int, damage: int) -> str:
        bonus = logic.shard_bonus(self.state, user_id)
        bonus_note = f" Your shards added {int(bonus * 100)}%." if bonus else ""
        team = self.state.teams[user_id]
        return f"You struck Krampus for **{damage}** damage for **{team}**.{bonus_note}"

    async def _finished(self, channel, user) -> None:
        """Krampus just fell: stop the timer, grant, and announce."""
        if self.finale_timer is not None:
            self.finale_timer.cancel()
        rewards = await self._grant_rewards()
        await channel.send(
            self._ending_text(rewards, f"🎉 **Krampus is defeated!** {user.mention} landed the final blow."),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def strike(self, interaction: discord.Interaction):
        """The Strike button. It always strikes for the person who pressed it."""
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        error, damage = await self._strike(interaction.user.id)
        if error:
            return await interaction.response.send_message(error, ephemeral=True)
        embed, file = self._embed()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=BossView(self.state.phase))
        if self.state.phase == "defeated":
            return await self._finished(interaction.channel, interaction.user)
        await interaction.followup.send(self._strike_note(interaction.user.id, damage), ephemeral=True)

    # ---- commands ---------------------------------------------------------

    @commands.group(name="krampus", invoke_without_command=True)
    @commands.guild_only()
    async def krampus(self, ctx):
        """Show Krampus's health and phase, and which team you are on."""
        embed, file = self._embed()
        embed.add_field(name="Your team", value=self.team_line(ctx.author.id), inline=False)
        await ctx.send(embed=embed, file=file)

    def team_line(self, user_id: int) -> str:
        team = self.state.teams.get(user_id)
        if team is None:
            if self.state.phase == "final":
                return "Not on a team yet. Press **Strike** to join one."
            if self.state.phase in logic.ENDED:
                return "You did not join a team this season."
            return "Not on a team yet. Open a calendar gift (`$cal`) or a present to join one."
        damage = logic.season_damage(self.state).get(user_id, 0)
        return f"{TEAM_EMOJI[team]} **{team}** · your damage this season: **{damage:,}**"

    @krampus.command(name="strike", aliases=["hit"])
    @commands.guild_only()
    async def krampus_strike(self, ctx):
        """Strike Krampus during the finale. Works through `$alt` for your linked alt."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        error, damage = await self._strike(ctx.author.id)
        if error:
            return await ctx.send(error)
        if self.finale_message is not None:
            try:
                embed, file = self._embed()
                await self.finale_message.edit(embed=embed, attachments=[file], view=BossView(self.state.phase))
            except discord.HTTPException:
                log.warning("Could not update the finale board after a strike", exc_info=True)
        if self.state.phase == "defeated":
            return await self._finished(ctx.channel, ctx.author)
        await ctx.send(f"{ctx.author.display_name}: " + self._strike_note(ctx.author.id, damage), allowed_mentions=discord.AllowedMentions.none())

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
        self.dirty = True
        lines = [f"{member.display_name} → {drafted[member.id]}" for member in members]
        await ctx.send("Teams assigned:\n" + "\n".join(lines)[:1800], allowed_mentions=discord.AllowedMentions.none())

    @krampus.command(name="damage")
    @is_gm()
    async def krampus_damage(self, ctx, amount: int, member: discord.Member):
        """[GM] Add damage from a player, up to their daily cap. Unassigned players join the smaller team."""
        if self.state.phase not in ("ticking", "vulnerable"):
            return await ctx.send("Season damage is closed. During the finale, players strike instead.")
        team = await self.join(member.id)
        try:
            counted = logic.apply_damage(self.state, member.id, amount, self._day())
            self.dirty = True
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
        """[GM] Start the final fight in this channel. Only works once Krampus is vulnerable."""
        try:
            logic.start_finale(self.state, time.time())
        except BossError as error:
            return await ctx.send(str(error))
        self.finale_channel_id = ctx.channel.id
        await self.save()
        embed, file = self._embed()
        self.finale_message = await ctx.send(embed=embed, file=file, view=BossView("final"))
        self.finale_timer = asyncio.create_task(self._finale_countdown(ctx.channel))

    @krampus.command(name="rewards")
    @is_gm()
    async def krampus_rewards(self, ctx):
        """[GM] Show who would get what right now."""
        rewards = logic.rewards_for(self.state)
        winner = rewards["winner"] or "No winner yet"
        flakes = sum(rewards["snowflakes"].values())
        await ctx.send(
            f"Winner: {winner}\nPet: {len(rewards['pet'])} players\n"
            f"Finale snowflakes: {flakes:,} across {len(rewards['snowflakes'])} players\n"
            f"Devoted ({logic.DEVOTED_DAYS}+ active days): {len(rewards['devoted'])} players\n"
            f"Regulars scaling Krampus: {logic.regulars(self.state)}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @krampus.command(name="nextday")
    @is_gm()
    async def krampus_nextday(self, ctx):
        """[GM test] Move the clock forward one day so the daily cap resets."""
        if not common.TEST_MODE:
            return await ctx.send("Only available in test mode.")
        self.sim_day_offset += 1
        await ctx.send("Test clock moved forward. Daily caps are fresh.")

    @krampus.command(name="weaken")
    @is_gm()
    async def krampus_weaken(self, ctx):
        """[GM test] Drop Krampus straight to his weak point so the finale can be tested."""
        if not common.TEST_MODE:
            return await ctx.send("Only available in test mode.")
        if self.state.phase != "ticking":
            return await ctx.send("Krampus is already past the season phase.")
        logic.weaken(self.state)
        self.dirty = True
        await ctx.send(f"Krampus is worn down to {self.state.hp:,} HP and vulnerable. Run `krampus finale` to start the fight.")

    @krampus.command(name="reset")
    @is_gm()
    async def krampus_reset(self, ctx):
        """[GM test] Start Krampus over. Clears all damage, teams, shards, and the test grant log."""
        if not common.TEST_MODE:
            return await ctx.send("Only available in test mode.")
        if self.finale_timer is not None:
            self.finale_timer.cancel()
        self.state = BossState()
        self.dirty = True
        self.sim_day_offset = 0
        self.grant_log.clear()
        await ctx.send("Krampus is reset to full health.")
