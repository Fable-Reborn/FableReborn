"""Krampus: a boss that wears down over the season, then fights the two teams in a finale.

The finale plays itself, like the legendary raid: a GM opens it, the bot pings the event role in the
status channel, and everyone on a team is in the fight. Players not on a team yet can press Join
during the 15-minute gathering. Then 20 automatic rounds play out on one message.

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
from ..common import acting_ids, can_play, ctx_can_play, denied_text, owner_check
from . import flavor, logic
from .art import render_boss
from .logic import BossError, BossState, TEAM_NAMES

log = logging.getLogger(__name__)

BOARD_FILENAME = "krampus.png"
PHASE_TEXT = {
    "ticking": (
        "Krampus is growing stronger. Open your advent presents (`$cal`) to wear him down. "
        "He grows tougher as more players keep coming back."
    ),
    "vulnerable": "He is weakened! The finale starts when a GM calls it. Damage now still counts for your team.",
    "gathering": (
        "The finale is gathering! Everyone on a team is in the fight automatically. Not on a team yet? "
        "Press **Join the fight** on the finale post, or use `$krampus join`. "
        "Once it starts, the fight plays itself: every fighter strikes every round."
    ),
    "final": (
        f"The finale is on! Every fighter strikes each round, for {logic.FINALE_ROUNDS} rounds. "
        "Krampus shards from golden presents make your strikes harder."
    ),
    "defeated": "Krampus is defeated. Loot goes to the winning team first.",
    "escaped": "Krampus got away. The team that hit him hardest in the finale still wins.",
}
PHASE_COLOUR = {
    "ticking": 0x7A1F24,
    "vulnerable": 0xF6C446,
    "gathering": 0xF6C446,
    "final": 0xE4572E,
    "defeated": 0x3FA35B,
    "escaped": 0x5B6B8C,
}
CRATE_LABELS = {"crate:legendary": "Legendary", "crate:fortune": "Fortune", "crate:divine": "Divine"}

TEAM_EMOJI = {"Snow Elves": "❄️", "Gingerbread Guard": "🍪"}
MEDALS = ("🥇", "🥈", "🥉")
TOP_COUNT = 10
SIDE_COUNT = 3
STATUS_MINUTES = 60
GATHER_REFRESH_SECONDS = 15  # how often the gathering post updates its fighter count


def _place(index: int) -> str:
    return MEDALS[index] if index < len(MEDALS) else f"**{index + 1}.**"


class JoinButton(discord.ui.Button):
    """Joins the person who pressed it. Persistent, so it keeps working after a restart."""

    def __init__(self, disabled: bool = False):
        super().__init__(label="Join the fight", emoji="⚔️", style=discord.ButtonStyle.danger,
                         disabled=disabled, custom_id="krampus:join")

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasBoss")
        if cog is None:
            return await interaction.response.send_message("The finale is closed.", ephemeral=True)
        if not can_play(interaction.channel_id, interaction.user) and interaction.channel_id != common.STATUS_CHANNEL_ID:
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        message = await cog.join_fight(interaction.user.id)
        await interaction.response.send_message(message, ephemeral=True)


class JoinView(discord.ui.View):
    def __init__(self, disabled: bool = False):
        super().__init__(timeout=None)
        self.add_item(JoinButton(disabled=disabled))


class ClaimButton(discord.ui.Button):
    def __init__(self, reward: str):
        super().__init__(label=f"{CRATE_LABELS[reward]} crate", style=discord.ButtonStyle.primary)
        self.reward = reward

    async def callback(self, interaction: discord.Interaction):
        view: ClaimView = self.view
        text = await view.cog.claim_devoted(view.owner_id, self.reward)
        view.stop()
        for item in view.children:
            item.disabled = True
        await interaction.response.edit_message(content=text, view=view)


class ClaimView(discord.ui.View):
    """The devoted crate pick. Only the player (or the main who opened it through `$alt`) can press."""

    def __init__(self, cog, owner_id: int, allowed: frozenset):
        super().__init__(timeout=300)
        self.cog, self.owner_id, self.allowed = cog, owner_id, allowed
        for reward in logic.DEVOTED_CHOICES:
            self.add_item(ClaimButton(reward))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in self.allowed:
            await interaction.response.send_message(
                "This pick belongs to someone else. Use `$krampus claim` for your own.", ephemeral=True)
            return False
        return True


class ChristmasBoss(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.state = BossState()
        self.rng = random.Random()
        self.sim_day_offset = 0  # test mode: `krampus nextday` moves the clock forward one day
        self.grant_log: list = []
        self.finale_task: asyncio.Task | None = None
        self.finale_channel_id: int | None = None
        self.gather_message_id: int | None = None  # the ping post with the Join button
        self.fight_message_id: int | None = None  # the live fight post, edited every round
        self.status_message_id: int | None = None  # the hourly status post in the status channel
        self.devoted_claims: dict = {}  # user_id -> crate kind they picked
        self.round_log: list = []  # short lines about the last few rounds, for the live post
        self.story: list = []  # what happened in the latest round, told as a story, for the live post
        self.recent_lines: list = []  # story lines used lately, so they don't repeat
        self.dirty = False  # unsaved changes; the save loop writes them every 30 seconds

    # ---- saving ---------------------------------------------------------------
    # Krampus is saved to christmas_event_state every 30 seconds when something changed, and at once
    # at every step of the finale. A crash loses at most 30 seconds of season damage, and the finale
    # picks up where it stopped.

    async def cog_load(self):
        if self.bot is not None and hasattr(self.bot, "add_view"):
            self.bot.add_view(JoinView())
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            log.warning("Krampus: no database pool, his state is kept in memory only")
            return
        await store.create_tables(pool)
        data = await store.load_state(pool, "krampus")
        if data:
            self.state = logic.from_dict(data["state"])
            self.finale_channel_id = data.get("finale_channel_id")
            self.gather_message_id = data.get("gather_message_id")
            self.fight_message_id = data.get("fight_message_id")
            self.status_message_id = data.get("status_message_id")
            self.round_log = list(data.get("round_log") or [])
            self.story = list(data.get("story") or [])
            log.info("Krampus: loaded (%s, %s HP, %s players)", self.state.phase, self.state.hp, len(self.state.teams))
        self.devoted_claims = await store.load_devoted_claims(pool)
        self.autosave.start()
        self.status_loop.start()
        if self.state.phase in ("gathering", "final"):
            # The bot restarted mid-finale: carry on from where it stopped.
            self.finale_task = asyncio.create_task(self._run_finale())

    def cog_unload(self):
        if self.finale_task is not None:
            self.finale_task.cancel()
        for loop in (self.autosave, self.status_loop):
            if loop.is_running():
                loop.cancel()
        if self.dirty and getattr(self.bot, "pool", None) is not None:
            asyncio.create_task(self.save())

    async def save(self) -> None:
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return
        self.dirty = False
        data = {
            "state": logic.to_dict(self.state),
            "finale_channel_id": self.finale_channel_id,
            "gather_message_id": self.gather_message_id,
            "fight_message_id": self.fight_message_id,
            "status_message_id": self.status_message_id,
            "round_log": self.round_log[-6:],
            "story": self.story,
        }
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

    async def _has_character(self, user_id: int) -> bool:
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return True
        async with pool.acquire() as conn:
            return await store.has_character(conn, user_id)

    # ---- helpers ----------------------------------------------------------

    def _day(self) -> int:
        today = datetime.now(timezone.utc).date().toordinal()
        return today + self.sim_day_offset

    def _team_counts(self) -> dict:
        return {name: sum(1 for team in self.state.teams.values() if team == name) for name in TEAM_NAMES}

    def _embed(self) -> tuple:
        state = self.state
        embed = discord.Embed(title="🎅 Krampus", description=PHASE_TEXT[state.phase], colour=PHASE_COLOUR[state.phase])
        if state.phase == "gathering":
            embed.add_field(name="Fight starts", value=f"<t:{int(state.gather_ends)}:R> · **{len(state.joined)}** joined", inline=False)
        elif state.phase == "final":
            embed.add_field(
                name="Fight",
                value=f"Round **{state.round}/{logic.FINALE_ROUNDS}** · **{len(state.joined)}** fighters · **{state.hp:,}** HP left"
                + (" 🔥" if state.phase == "final" and state.hp <= state.weak_hp * 0.25 else ""),
                inline=False,
            )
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
            "final" if state.phase == "gathering" else state.phase,
            state.team_damage,
            team_counts=self._team_counts(),
            final_damage=state.final_damage,
            max_hp=state.max_hp,
            weak_hp=state.weak_hp,
        )
        return embed, discord.File(io.BytesIO(png), filename=BOARD_FILENAME)

    def leaderboard_embed(self, viewer_id: int | None) -> discord.Embed:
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
            lines.append("No damage yet. Open your advent present (`$cal`) to get on the board!")
        for index, (user_id, score) in enumerate(ranked[:TOP_COUNT]):
            team = TEAM_EMOJI.get(state.teams.get(user_id), "")
            lines.append(f"{_place(index)} <@{user_id}> {team} · **{score:,}**")
        position = next((index for index, (user_id, _score) in enumerate(ranked) if user_id == viewer_id), None)
        if position is not None and position >= TOP_COUNT:
            lines.append(f"\nYou: **#{position + 1}** · {ranked[position][1]:,} dmg")

        embed = discord.Embed(title="🏆 Krampus Leaderboard", description="\n".join(lines), colour=PHASE_COLOUR[state.phase])
        calendar = self.bot.get_cog("ChristmasCalendar") if self.bot is not None else None
        if calendar is not None:
            top = logic.ranking(calendar.golden_counts())[:SIDE_COUNT]
            if top:
                value = "\n".join(f"{_place(i)} <@{user_id}> · **{count}** found" for i, (user_id, count) in enumerate(top))
                embed.add_field(name="✨ Golden presents found", value=value, inline=False)
        footer = f"Season damage is capped at {logic.DAILY_CAP} per player per day."
        if finale:
            footer = "The team with the most finale damage wins first loot."
        if common.TEST_MODE:
            footer += " Test mode: nothing is granted."
        embed.set_footer(text=footer)
        return embed

    # ---- the status channel ---------------------------------------------------

    def _status_channel(self):
        return self._channel(common.STATUS_CHANNEL_ID)

    def _channel(self, channel_id):
        get = getattr(self.bot, "get_channel", None)
        return get(channel_id) if get is not None and channel_id is not None else None

    async def _fetch(self, channel, message_id):
        if channel is None or message_id is None:
            return None
        try:
            return await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden):
            return None
        except discord.HTTPException:
            log.warning("Krampus: could not fetch message %s", message_id, exc_info=True)
            return None

    async def refresh_status(self) -> None:
        """Edits the one status post in the status channel (Krampus plus the leaderboard), or posts it
        again if it was deleted."""
        channel = self._status_channel()
        if channel is None:
            return
        embed, file = self._embed()
        embed.set_footer(text=f"Updates every hour. Check any time with $krampus.{' Test mode.' if common.TEST_MODE else ''}")
        embeds = [embed, self.leaderboard_embed(None)]
        message = await self._fetch(channel, self.status_message_id)
        try:
            if message is not None:
                await message.edit(embeds=embeds, attachments=[file])
                return
            message = await channel.send(embeds=embeds, file=file, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Krampus: could not update the status post", exc_info=True)
            return
        self.status_message_id = message.id
        await self.save()

    @tasks.loop(minutes=STATUS_MINUTES)
    async def status_loop(self):
        await self.refresh_status()
        if self.state.phase == "vulnerable" and not self.state.weakened_announced:
            await self._announce_weakened()

    @status_loop.before_loop
    async def _before_status(self):
        await self.bot.wait_until_ready()

    async def _announce_weakened(self) -> None:
        self.state.weakened_announced = True
        self.dirty = True
        channel = self._status_channel()
        if channel is None:
            return
        try:
            await channel.send(
                "🩸 **Krampus is weakened!** The season has worn him down. A GM will call the finale soon. "
                "Until then, every present still counts for your team."
            )
        except discord.HTTPException:
            log.warning("Krampus: could not post the weakened news", exc_info=True)

    def _check_weakened(self) -> None:
        """Called after damage. The moment Krampus turns vulnerable, say so in the status channel."""
        if self.state.phase != "vulnerable" or self.state.weakened_announced:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (offline tests): the hourly status loop will announce it
        asyncio.create_task(self._announce_weakened())

    def _ping_role(self, guild):
        if guild is None:
            return None
        if common.PING_ROLE_ID is not None:
            return guild.get_role(common.PING_ROLE_ID)
        wanted = common.PING_ROLE_NAME.lower()
        return discord.utils.find(lambda role: role.name.lower() == wanted, guild.roles)

    # ---- payouts --------------------------------------------------------------

    async def _grant_rewards(self) -> dict:
        """Pays out the finale once. Players without a character are skipped. Devoted players pick
        their bonus crate themselves afterwards, with `$krampus claim`."""
        rewards = logic.rewards_for(self.state)
        if self.state.rewards_granted:
            return rewards
        payouts: dict[int, list] = {}
        for user_id in rewards["pet"]:
            payouts.setdefault(user_id, []).append(logic.WINNER_REWARD)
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
            f"{opener} **{winner}** takes first loot.\n"
            f"🥚 {len(rewards['pet'])} players on the winning team get a Krampus egg.\n"
            f"❄️ {len(rewards['strikers'])} fighters get snowflakes.\n"
            f"🎁 {len(rewards['devoted'])} devoted players ({logic.DEVOTED_DAYS}+ active days) can now pick a "
            "Legendary, Fortune or Divine crate with `$krampus claim`."
        )

    async def claim_devoted(self, user_id: int, reward: str) -> str:
        """Grants a devoted player's crate pick, once. Returns the reply."""
        if reward not in logic.DEVOTED_CHOICES:
            return "That isn't one of the choices."
        if self.state.phase not in logic.ENDED:
            return "The devoted crate opens once the finale is over."
        days = logic.active_days(self.state).get(user_id, 0)
        if days < logic.DEVOTED_DAYS:
            return f"The devoted crate is for players active on {logic.DEVOTED_DAYS}+ days. You were active on {days}."
        if user_id in self.devoted_claims:
            return f"You already picked a {CRATE_LABELS[self.devoted_claims[user_id]]} crate."
        self.devoted_claims[user_id] = reward  # held first, so a double press can't grant twice
        pool = getattr(self.bot, "pool", None)
        if common.TEST_MODE or pool is None:
            self.grant_log.append((user_id, [(reward, 1)]))
        else:
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        fresh = await store.claim_devoted(conn, user_id, reward)
            except store.NoCharacter:
                self.devoted_claims.pop(user_id, None)
                return store.NO_CHARACTER
            except Exception:
                self.devoted_claims.pop(user_id, None)
                log.exception("Krampus: devoted claim failed for %s", user_id)
                return "Something went wrong and nothing was taken. Try again in a moment."
            if not fresh:
                return "You already picked your devoted crate."
        return f"🎁 Thanks for sticking with it all season! A **{CRATE_LABELS[reward]} crate** is yours."

    # ---- the finale -------------------------------------------------------------

    async def join_fight(self, user_id: int) -> str:
        """Joins a player to the finale during the gathering. Returns the reply."""
        if self.state.phase == "final":
            return "The fight has already started. Join quicker next time!"
        if self.state.phase != "gathering":
            return "The finale is not taking fighters right now."
        if user_id in self.state.joined:
            return "You're already in the fight: everyone on a team fights automatically. It plays itself, so sit back and watch!"
        if not await self._has_character(user_id):
            return store.NO_CHARACTER
        team = await self.join(user_id)
        try:
            if not logic.join_finale(self.state, user_id):
                return "You're already in the fight."
        except BossError as error:
            return str(error)
        self.dirty = True
        bonus = logic.shard_bonus(self.state, user_id)
        shards = f" Your Krampus shards add **{int(bonus * 100)}%** to every strike." if bonus else ""
        return (
            f"{TEAM_EMOJI[team]} You joined the fight for the **{team}**!{shards} "
            f"It starts <t:{int(self.state.gather_ends)}:R> and plays itself: you strike every round."
        )

    def _rally_line(self) -> str:
        """'🍪 Gingerbread Guard is outnumbered 27-21 and strikes 29% harder!' or empty when even."""
        sizes = logic.team_sizes(self.state)
        lines = []
        for name, multiplier in self.state.rally.items():
            if multiplier > 1.0 and sizes.get(name):
                other = max(sizes.values())
                lines.append(f"{TEAM_EMOJI[name]} **{name}** is outnumbered {other}-{sizes[name]} and strikes "
                             f"**{round((multiplier - 1) * 100)}%** harder!")
        return "\n".join(lines)

    def _tug_line(self) -> str:
        """❄️ 54% 🟦🟦🟦🟦🟦🟫🟫🟫🟫🟫 46% 🍪: the finale damage race, readable on a phone."""
        first, second = TEAM_NAMES
        a, b = (self.state.final_damage.get(name, 0) for name in TEAM_NAMES)
        share = a / (a + b) if a + b else 0.5
        blocks = max(0, min(10, round(share * 10)))
        bar = "🟦" * blocks + "🟫" * (10 - blocks)
        left = round(share * 100)
        if a == b:
            lead = "Dead even!"
        else:
            ahead = first if a > b else second
            lead = f"{TEAM_EMOJI[ahead]} **{ahead}** lead by **{abs(a - b):,}**"
        return f"{TEAM_EMOJI[first]} **{left}%** {bar} **{100 - left}%** {TEAM_EMOJI[second]}\n{lead}"

    def _fight_embed(self, result: dict | None = None) -> tuple:
        embed, file = self._embed()
        embed.title = f"⚔️ Krampus Finale · Round {self.state.round}/{logic.FINALE_ROUNDS}"
        if self.story:
            embed.description = "\n".join(self.story)[:4000]
        embed.add_field(name="Tug of war", value=self._tug_line(), inline=False)
        rally = self._rally_line()
        if rally:
            embed.add_field(name="Outnumbered rally", value=rally, inline=False)
        if self.round_log:
            embed.add_field(name="Last rounds", value="\n".join(self.round_log[-4:])[:1024], inline=False)
        if self.state.chained and self.state.phase == "final":
            chained = ", ".join(f"<@{user}>" for user in self.state.chained[:10])
            more = len(self.state.chained) - 10
            embed.add_field(name="🎒 Stuffed in the sack next round", value=chained + (f" +{more} more" if more > 0 else ""), inline=False)
        return embed, file

    def _round_line(self, result: dict) -> str:
        top_user, top_damage = result["top"]
        line = f"**R{result['round']}**: {result['fighters']} struck for **{result['damage']:,}**"
        if top_user is not None:
            name = flavor.hit_name(result.get("top_crit", False), logic.shard_bonus(self.state, top_user) > 0)
            line += f" · {name} <@{top_user}> **{top_damage}**"
        if result.get("crits"):
            line += f" · 🍭×{result['crits']}"
        if result.get("event"):
            line += f" · {flavor.EVENTS[result['event']][0]}"
        if result["chained"]:
            line += f" · 🎒 {len(result['chained'])}"
        return line

    def _narrate(self, result: dict) -> list:
        """The story of one round: any event, a lead change, a line of action, Krampus's taunt."""
        lines = []
        event = result.get("event")
        if event:
            title, text = flavor.EVENTS[event]
            lines.append(f"{title} {text}")
            if event == "naughty" and result.get("naughty"):
                lines.append("📜 On the list: " + ", ".join(f"<@{u}>" for u in result["naughty"]))
            if event == "miracle" and result.get("freed"):
                lines.append(f"✨ {len(result['freed'])} fighter{'s' if len(result['freed']) != 1 else ''} burst out of the sack!")
        if result.get("lead_changed") and result.get("leader"):
            lead = flavor.pick(self.rng, flavor.LEAD_CHANGE, self.recent_lines)
            lines.append(lead.format(team=f"{TEAM_EMOJI[result['leader']]} {result['leader']}"))
        elif result.get("finisher") is None:
            top_user = result["top"][0]
            team = self.state.teams.get(top_user) if top_user is not None else None
            if team is None or self.rng.random() < 0.25:
                lines.append(flavor.pick(self.rng, flavor.KRAMPUS_LINES, self.recent_lines))
            else:
                line = flavor.pick(self.rng, flavor.TEAM_LINES[team], self.recent_lines)
                lines.append(line.format(who=f"<@{top_user}>"))
        if result.get("crossed") and result.get("finisher") is None:
            mark = min(result["crossed"])
            lines.append(flavor.pick(self.rng, flavor.TAUNTS[mark], self.recent_lines))
        return lines

    async def _run_finale(self) -> None:
        """Runs the finale from wherever it is: the gathering, then the rounds, then the payout."""
        try:
            await self._gather()
            if self.state.phase == "final":
                await self._fight()
            if self.state.phase in logic.ENDED:
                await self._finish()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Krampus: the finale runner failed")

    async def _gather(self) -> None:
        channel = self._channel(self.finale_channel_id)
        shown = -1
        while self.state.phase == "gathering":
            left = self.state.gather_ends - time.time()
            if left <= 0:
                break
            if len(self.state.joined) != shown:
                shown = len(self.state.joined)
                message = await self._fetch(channel, self.gather_message_id)
                if message is not None:
                    embed, file = self._embed()
                    try:
                        await message.edit(embed=embed, attachments=[file], view=JoinView())
                    except discord.HTTPException:
                        pass
            await asyncio.sleep(min(left, GATHER_REFRESH_SECONDS))
        if self.state.phase != "gathering":
            return
        logic.begin_fight(self.state)
        await self.save()
        message = await self._fetch(channel, self.gather_message_id)
        if message is not None:
            try:
                embed, file = self._embed()
                await message.edit(embed=embed, attachments=[file], view=JoinView(disabled=True))
            except discord.HTTPException:
                pass
        if channel is not None and self.state.phase == "final":
            fighters = len(self.state.joined)
            embed, file = self._fight_embed()
            try:
                fight = await channel.send(
                    f"⚔️ **The fight begins!** {fighters} fighter{'s' if fighters != 1 else ''} take on Krampus."
                    + (f"\n{self._rally_line()}" if self._rally_line() else ""),
                    embed=embed, file=file, allowed_mentions=discord.AllowedMentions.none(),
                )
                self.fight_message_id = fight.id
                await self.save()
            except discord.HTTPException:
                log.warning("Krampus: could not post the fight", exc_info=True)

    async def _fight(self) -> None:
        channel = self._channel(self.finale_channel_id)
        while self.state.phase == "final":
            await asyncio.sleep(logic.ROUND_SECONDS)
            result = logic.play_round(self.state, self.rng)
            self.round_log.append(self._round_line(result))
            self.story = self._narrate(result)
            if result["finisher"] is not None:
                self.round_log.append(f"💥 <@{result['finisher']}> landed the final blow!")
                self.story.append(flavor.pick(self.rng, flavor.FINAL_BLOW, self.recent_lines).format(who=result["finisher"]))
            elif self.state.phase == "escaped":
                self.story.append(flavor.pick(self.rng, flavor.ESCAPE, self.recent_lines))
            await self.save()
            message = await self._fetch(channel, self.fight_message_id)
            if message is not None:
                embed, file = self._fight_embed(result)
                try:
                    await message.edit(embed=embed, attachments=[file])
                except discord.HTTPException:
                    log.warning("Krampus: could not update the fight", exc_info=True)
            if self.state.phase in logic.ENDED and channel is not None:
                # The big finish gets its own message, before the results.
                try:
                    await channel.send(self.story[-1], allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, IndexError):
                    log.warning("Krampus: could not post the finish", exc_info=True)

    async def _finish(self) -> None:
        if self.state.rewards_granted:
            return
        rewards = await self._grant_rewards()
        channel = self._channel(self.finale_channel_id)
        if self.state.phase == "defeated":
            finisher = next((line for line in reversed(self.round_log) if "final blow" in line), "")
            opener = f"🎉 **Krampus is defeated!** {finisher}"
        else:
            opener = "💨 **Krampus broke free and got away!**"
        if channel is not None:
            embed = self.leaderboard_embed(None)
            try:
                await channel.send(self._ending_text(rewards, opener), embed=embed,
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.warning("Krampus: could not post the result", exc_info=True)
        await self.refresh_status()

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
        self._check_weakened()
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
            if self.state.phase == "gathering":
                return "Not on a team yet. Join the finale (`$krampus join`) to get on one."
            if self.state.phase in ("final",) + logic.ENDED:
                return "You did not join a team this season."
            return "Not on a team yet. Open an advent present (`$cal`) to join one."
        damage = logic.season_damage(self.state).get(user_id, 0)
        line = f"{TEAM_EMOJI[team]} **{team}** · your damage this season: **{damage:,}**"
        if self.state.phase == "gathering":
            line += "\n✅ You're in the finale automatically." if user_id in self.state.joined else "\nJoin the finale with `$krampus join`!"
        elif self.state.phase == "final" and user_id in self.state.joined:
            line += f"\n⚔️ Finale damage: **{self.state.player_final_damage.get(user_id, 0):,}**"
        return line

    @krampus.command(name="join", aliases=["strike", "hit"])
    @commands.guild_only()
    async def krampus_join(self, ctx):
        """Join the finale while it's gathering, if you're not on a team yet (team players are in
        automatically). Works through `$alt` for your linked alt."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        await ctx.send(f"{ctx.author.display_name}: " + await self.join_fight(ctx.author.id),
                       allowed_mentions=discord.AllowedMentions.none())

    @krampus.command(name="claim")
    @commands.guild_only()
    async def krampus_claim(self, ctx):
        """After the finale: players active on 15+ days pick a Legendary, Fortune or Divine crate."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        user_id = ctx.author.id
        if self.state.phase not in logic.ENDED:
            return await ctx.send("The devoted crate opens once the finale is over.")
        days = logic.active_days(self.state).get(user_id, 0)
        if days < logic.DEVOTED_DAYS:
            return await ctx.send(
                f"The devoted crate is for players active on {logic.DEVOTED_DAYS}+ days. You were active on {days}.")
        if user_id in self.devoted_claims:
            return await ctx.send(f"You already picked a {CRATE_LABELS[self.devoted_claims[user_id]]} crate.")
        await ctx.send(
            f"🎁 {ctx.author.display_name}, you were active on **{days}** days. Pick your crate:",
            view=ClaimView(self, user_id, acting_ids(ctx)),
            allowed_mentions=discord.AllowedMentions.none(),
        )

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
        if self.state.phase not in ("ticking", "vulnerable"):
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
            return await ctx.send("Season damage is closed once the finale starts.")
        team = await self.join(member.id)
        try:
            counted = logic.apply_damage(self.state, member.id, amount, self._day())
            self.dirty = True
        except BossError as error:
            return await ctx.send(str(error))
        self._check_weakened()
        note = "" if counted == amount else f" (capped: {amount} asked, {counted} counted)"
        vulnerable = " Krampus is vulnerable!" if self.state.phase == "vulnerable" else ""
        await ctx.send(
            f"{member.display_name} ({team}) dealt {counted} damage{note}. Krampus has {self.state.hp:,} HP left.{vulnerable}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @krampus.command(name="finale")
    @is_gm()
    async def krampus_finale(self, ctx):
        """[GM] Open the finale: pings the event role in the status channel, puts everyone on a team in
        the fight, takes new fighters for 15 minutes, then plays the fight out. Only works once Krampus is vulnerable."""
        channel = self._status_channel() or ctx.channel
        try:
            logic.start_gathering(self.state, time.time())
        except BossError as error:
            return await ctx.send(str(error))
        self.finale_channel_id = channel.id
        self.round_log, self.story = [], []
        role = self._ping_role(getattr(channel, "guild", None))
        ping = f"{role.mention} " if role is not None else ""
        embed, file = self._embed()
        message = await channel.send(
            f"{ping}🔔 **The Krampus finale is gathering!** Everyone on a team is already in the fight "
            f"(**{len(self.state.joined)}** fighters). Not on a team yet? Press **Join the fight** (or `$krampus join`) "
            f"in the next {logic.GATHER_MINUTES} minutes. Then the fight plays itself over "
            f"{logic.FINALE_ROUNDS} rounds: every fighter strikes every round, and Krampus chains a few "
            "fighters each round so they sit out the next one. A team with fewer fighters strikes harder to make up for it.",
            embed=embed, file=file, view=JoinView(),
            allowed_mentions=discord.AllowedMentions(roles=[role] if role is not None else False, users=False, everyone=False),
        )
        self.gather_message_id = message.id
        await self.save()
        if channel.id != ctx.channel.id:
            await ctx.send(f"The finale is open in {channel.mention}. It starts <t:{int(self.state.gather_ends)}:R>.")
        if role is None:
            await ctx.send(f"Note: no `{common.PING_ROLE_NAME}` role was found, so nobody was pinged.")
        self.finale_task = asyncio.create_task(self._run_finale())

    @krampus.command(name="status")
    @is_gm()
    async def krampus_status(self, ctx):
        """[GM] Refresh the status post in the event channel now."""
        if self._status_channel() is None:
            return await ctx.send("The status channel can't be found. Check STATUS_CHANNEL_ID in common.py.")
        await self.refresh_status()
        await ctx.send("Status post refreshed.")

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
            f"Devoted ({logic.DEVOTED_DAYS}+ active days): {len(rewards['devoted'])} players, "
            f"{len(self.devoted_claims)} picked their crate\n"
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
        if self.finale_task is not None:
            self.finale_task.cancel()
        self.state = BossState()
        self.dirty = True
        self.sim_day_offset = 0
        self.grant_log.clear()
        self.devoted_claims.clear()
        self.round_log, self.story = [], []
        await ctx.send("Krampus is reset to full health.")
