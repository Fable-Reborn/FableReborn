"""Elf Hunt: a personal 5x5 board of presents with 3 elves (and sometimes Santa) hiding in them.

Part of the christmasevent cog, with its own on/off switch (`$elfhunt open` / `$elfhunt close`).
One pick every 10 minutes, up to 6 saved, 18 a day. Built to read well on a phone: every button is a
single emoji or digit, and the stats are short lines rather than side-by-side fields.
When the hunt ends, a GM runs `$elfhunt award`: the top 10 are frozen and each picks a prize with
`$elfhunt claim` (once, saved in the database).
Test mode grants nothing and logs what would be granted.
"""

import asyncio
import copy
import json
import logging
import random
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands

from utils.checks import is_gm

from .. import common, store
from ..common import acting_ids, ctx_can_play, denied_text, owner_check, reward_line
from . import logic
from .logic import ELF, SANTA, HuntError

log = logging.getLogger(__name__)

HUNT_COLOUR = 0xB81C26
SANTA_COLOUR = 0xF6C446
MEDALS = ("🥇", "🥈", "🥉")


def _wait_text(seconds: int) -> str:
    minutes, seconds = divmod(max(0, seconds), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


class PresentButton(discord.ui.Button):
    def __init__(self, cell: int, value: str | None):
        row = cell // logic.SIZE
        if value is None:
            super().__init__(emoji="🎁", style=discord.ButtonStyle.danger, row=row)
        elif value == ELF:
            super().__init__(emoji="🧝", style=discord.ButtonStyle.success, row=row, disabled=True)
        elif value == SANTA:
            super().__init__(emoji="🎅", style=discord.ButtonStyle.primary, row=row, disabled=True)
        else:
            super().__init__(label=value, style=discord.ButtonStyle.secondary, row=row, disabled=True)
        self.cell = cell

    async def callback(self, interaction: discord.Interaction):
        await self.view.cog.press(interaction, self.view, self.cell)


class HuntView(discord.ui.View):
    """One player's board. Only that player (or the main who opened it through `$alt`) can press it."""

    def __init__(self, cog, owner_id: int, owner_name: str, allowed: frozenset, board: logic.Board, board_no: int):
        super().__init__(timeout=900)
        self.cog, self.owner_id, self.owner_name, self.allowed = cog, owner_id, owner_name, allowed
        self.board_no = board_no  # boards cleared when this board was dealt; a press on an older board is refused
        for cell in range(logic.CELLS):
            self.add_item(PresentButton(cell, board.opened.get(cell)))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        problem = owner_check(interaction, self.allowed, "elf hunt board", "$elfhunt")
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return False
        return True


class PrizeButton(discord.ui.Button):
    def __init__(self, key: str, label: str):
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        view: PrizeView = self.view
        text = await view.cog.claim_prize(view.owner_id, self.key)
        view.stop()
        for item in view.children:
            item.disabled = True
        await interaction.response.edit_message(content=text, view=view)


class PrizeView(discord.ui.View):
    """A top-10 player's prize pick. Only that player (or the main who opened it through `$alt`)."""

    def __init__(self, cog, owner_id: int, allowed: frozenset, choices):
        super().__init__(timeout=300)
        self.cog, self.owner_id, self.allowed = cog, owner_id, allowed
        for key, label, _crates in choices:
            self.add_item(PrizeButton(key, label))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        problem = owner_check(interaction, self.allowed, "prize pick", "$elfhunt claim")
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return False
        return True


class ChristmasElfHunt(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.hunters: dict = {}  # user_id -> logic.Hunter
        self.locks: dict = {}  # user_id -> asyncio.Lock, so one player's picks run one at a time
        self.open = False  # GMs open the hunt with `$elfhunt open`
        self.awarded = False  # set by `$elfhunt award`; the hunt is over and the top 10 are frozen
        self.final: dict = {}  # user_id -> place (1-10), frozen at the award
        self.prizes: dict = {}  # user_id -> the choice key they picked
        self.rng = random.Random()
        self.grant_log: list = []

    # ---- saving ---------------------------------------------------------------

    async def cog_load(self):
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            log.warning("Elf Hunt: no database pool, boards are kept in memory only")
            return
        await store.create_tables(pool)
        for row in await store.load_hunters(pool):
            data = row["data"]
            if isinstance(data, str):
                data = json.loads(data)
            try:
                self.hunters[row["user_id"]] = logic.from_dict(data)
            except (KeyError, TypeError, ValueError):
                log.exception("Elf Hunt: could not load the board of %s", row["user_id"])
        settings = await store.load_state(pool, "elfhunt") or {}
        self.open = bool(settings.get("open"))
        self.awarded = bool(settings.get("awarded"))
        self.final = {int(uid): int(place) for uid, place in settings.get("final", [])}
        self.prizes = await store.load_elfhunt_prizes(pool)
        log.info("Elf Hunt: loaded %s boards, %s", len(self.hunters), "open" if self.open else "closed")

    async def _save_settings(self) -> None:
        pool = getattr(self.bot, "pool", None)
        if pool is not None:
            await store.save_state(pool, "elfhunt", {
                "open": self.open, "awarded": self.awarded,
                "final": [[uid, place] for uid, place in self.final.items()],
            })

    # ---- helpers ----------------------------------------------------------

    @staticmethod
    def _now() -> float:
        return time.time()

    @staticmethod
    def _day() -> int:
        return datetime.now(timezone.utc).date().toordinal()

    def _hunter(self, user_id: int) -> logic.Hunter:
        hunter = self.hunters.get(user_id)
        if hunter is None:
            hunter = self.hunters[user_id] = logic.new_hunter(self.rng, self._now())
        return hunter

    def _embed(self, user_id: int, name: str) -> discord.Embed:
        hunter = self._hunter(user_id)
        state = logic.status(hunter, self._now(), self._day())
        if state["left_today"] <= 0:
            picks = "🎯 Picks: **0** · fresh picks at 00:00 UTC"
        elif state["ready"] >= state["bank"] and state["bank"] >= logic.BANK_MAX:
            picks = f"🎯 Picks: **{state['ready']}** ready (full)"
        else:
            picks = f"🎯 Picks: **{state['ready']}** ready · next in {_wait_text(state['next_in'])}"
        lines = [
            f"Find the **{logic.ELVES} elves** hiding in the presents. An opened present shows how many "
            "elves are in the 8 around it. Santa hides on some boards.",
            "",
            picks,
            f"📅 Today: **{state['picks_today']}/{logic.DAILY_PICKS}** picks",
            f"🧝 This board: **{hunter.board.found()}/{logic.ELVES}** elves",
            f"❄️ Earned: **{hunter.snowflakes:,}** snowflakes · **{hunter.cleared}** boards cleared",
        ]
        if hunter.santas:
            lines.append(f"🎅 Santa found **{hunter.santas}** time{'s' if hunter.santas != 1 else ''}!")
        if not self.open:
            lines.append("\n🔒 The hunt is closed right now.")
        if common.TEST_MODE:
            lines.append("\n🧪 Test mode: nothing is granted.")
        embed = discord.Embed(title=f"🧝 Elf Hunt · {name}", description="\n".join(lines), colour=HUNT_COLOUR)
        embed.set_footer(
            text=f"Elf {logic.ELF_SNOWFLAKES} · Board cleared +{logic.CLEAR_SNOWFLAKES} · "
            "Santa: Legendary crate + 150 · $elfhunt top"
        )
        return embed

    def _message(self, user_id: int, name: str, allowed: frozenset):
        hunter = self._hunter(user_id)
        return self._embed(user_id, name), HuntView(self, user_id, name, allowed, hunter.board, hunter.cleared)

    def _result_text(self, result: dict, hunter: logic.Hunter) -> str:
        flakes = sum(amount for kind, amount in result["rewards"] if kind == "snowflakes")
        if result["kind"] == ELF:
            if result["cleared"]:
                return (f"🧝 **The last elf!** Board cleared: **+{flakes}** snowflakes "
                        f"({logic.ELF_SNOWFLAKES} + {logic.CLEAR_SNOWFLAKES} bonus). A fresh board is ready.")
            left = logic.ELVES - hunter.board.found()
            return f"🧝 **An elf!** +{flakes} snowflakes. {left} more to find."
        if result["kind"] == SANTA:
            got = ", ".join(reward_line(kind, amount) for kind, amount in result["rewards"])
            return f"🎅 **You found Santa!** He leaves you {got}!"
        hint = result["hint"]
        near = "No elves next to this one." if hint == 0 else f"**{hint}** elf{'s' if hint != 1 else ''} next to this one."
        return f"🎁 Empty. +{flakes} snowflake{'s' if flakes != 1 else ''}. {near}"

    async def _announce_santa(self, user_id: int) -> None:
        get = getattr(self.bot, "get_channel", None)
        channel = get(common.STATUS_CHANNEL_ID) if get and common.STATUS_CHANNEL_ID else None
        if channel is None:
            return
        try:
            await channel.send(
                f"🎅 <@{user_id}> found **Santa** in the Elf Hunt and won a **Legendary crate**! (`$elfhunt`)",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.warning("Elf Hunt: could not announce a Santa find", exc_info=True)

    # ---- picking ----------------------------------------------------------

    STALE = "That board is already finished. Here's your current one."

    async def pick(self, user_id: int, cell: int, board_no: int | None = None) -> tuple:
        """One pick for `user_id`. Returns (result or None, message). The board change and the reward
        are saved in one transaction; if that fails, the pick is undone. `board_no` is the board the
        pressed button belongs to; a press from a board that has since been cleared is refused."""
        if not self.open:
            return None, "The Elf Hunt is closed right now."
        lock = self.locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            hunter = self._hunter(user_id)
            if board_no is not None and board_no != hunter.cleared:
                return None, self.STALE
            before = copy.deepcopy(hunter)
            try:
                result = logic.pick(hunter, cell, self._now(), self._day(), self.rng)
            except HuntError as error:
                return None, str(error)
            pool = getattr(self.bot, "pool", None)
            if common.TEST_MODE or pool is None:
                self.grant_log.append((user_id, list(result["rewards"])))
            else:
                try:
                    async with pool.acquire() as conn:
                        async with conn.transaction():
                            await store.save_hunter(conn, user_id, logic.to_dict(hunter))
                            await store.grant_all(conn, user_id, result["rewards"])
                except store.NoCharacter:
                    self.hunters[user_id] = before
                    return None, store.NO_CHARACTER
                except Exception:
                    self.hunters[user_id] = before
                    log.exception("Elf Hunt: pick failed for %s", user_id)
                    return None, "Something went wrong and the pick wasn't used. Try again in a moment."
            return result, self._result_text(result, hunter)

    async def press(self, interaction: discord.Interaction, view: HuntView, cell: int):
        # HuntView.interaction_check already made sure the presser may use this board.
        result, text = await self.pick(view.owner_id, cell, view.board_no)
        if result is None and text == self.STALE:
            # Show the current board in place of the finished one.
            embed, new_view = self._message(view.owner_id, view.owner_name, view.allowed)
            await interaction.response.edit_message(embed=embed, view=new_view)
            return await interaction.followup.send(text, ephemeral=True)
        if result is None:
            return await interaction.response.send_message(text, ephemeral=True)
        embed, new_view = self._message(view.owner_id, view.owner_name, view.allowed)
        if result["kind"] == SANTA:
            embed.colour = SANTA_COLOUR
        await interaction.response.edit_message(embed=embed, view=new_view)
        await interaction.followup.send(text, ephemeral=True)
        if result["kind"] == SANTA:
            await self._announce_santa(view.owner_id)

    # ---- commands ---------------------------------------------------------

    @commands.group(name="elfhunt", aliases=["elves", "elf"], invoke_without_command=True)
    @commands.guild_only()
    async def elfhunt(self, ctx):
        """Your Elf Hunt board: find the elves hiding in the presents. Works through `$alt` for your alt."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        if not self.open:
            return await ctx.send("🔒 The Elf Hunt hasn't opened yet. Keep an eye on the event channel!")
        embed, view = self._message(ctx.author.id, ctx.author.display_name, acting_ids(ctx))
        await ctx.send(embed=embed, view=view)

    @elfhunt.command(name="top", aliases=["lb", "leaderboard"])
    async def elfhunt_top(self, ctx):
        """Most elves found this season, and everyone who found Santa."""
        ranked = logic.ranking(self.hunters)
        lines = []
        for index, (user_id, hunter) in enumerate(ranked[:logic.PRIZE_PLACES]):
            place = MEDALS[index] if index < len(MEDALS) else f"**{index + 1}.**"
            lines.append(f"{place} <@{user_id}> · **{hunter.elves}** elves · {hunter.cleared} boards")
        if not lines:
            lines.append("No elves found yet. Start with `$elfhunt`!")
        position = next((i for i, (uid, _h) in enumerate(ranked) if uid == ctx.author.id), None)
        if position is not None and position >= logic.PRIZE_PLACES:
            lines.append(f"\nYou: **#{position + 1}** · {ranked[position][1].elves} elves")
        lines.append("\n🎁 The top 10 win prizes when the hunt ends: " +
                     ("pick yours with `$elfhunt claim`." if self.awarded else "the top 3 most of all."))
        santas = [(h.santas, uid) for uid, h in self.hunters.items() if h.santas]
        embed = discord.Embed(title="🧝 Elf Hunt Leaderboard", description="\n".join(lines), colour=HUNT_COLOUR)
        if santas:
            value = "\n".join(f"<@{uid}>" + (f" ×{count}" if count > 1 else "") for count, uid in sorted(santas, reverse=True)[:10])
            embed.add_field(name="🎅 Found Santa", value=value, inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @elfhunt.command(name="open")
    @is_gm()
    async def elfhunt_open(self, ctx):
        """[GM] Open the Elf Hunt for everyone."""
        if self.awarded:
            return await ctx.send("The Elf Hunt is over and its prizes are out, so it can't open again.")
        self.open = True
        await self._save_settings()
        await ctx.send("🧝 The Elf Hunt is open! Players start with `$elfhunt`.")

    @elfhunt.command(name="close")
    @is_gm()
    async def elfhunt_close(self, ctx):
        """[GM] Close the Elf Hunt. Boards and totals are kept."""
        self.open = False
        await self._save_settings()
        await ctx.send("🔒 The Elf Hunt is closed. Boards and totals are kept.")

    # ---- end of the hunt ------------------------------------------------------

    def _prize_lines(self) -> list:
        lines = []
        for first, last, snowflakes, choices in logic.PRIZE_TIERS:
            places = MEDALS[first - 1] if first == last and first <= len(MEDALS) else f"#{first}-{last}"
            picks = " / ".join(label for _key, label, _crates in choices)
            lines.append(f"{places} **{snowflakes:,}** snowflakes + pick one: {picks}")
        return lines

    @elfhunt.command(name="award")
    @is_gm()
    async def elfhunt_award(self, ctx):
        """[GM] End the Elf Hunt: closes it, freezes the top 10 and lets them pick prizes. Once only."""
        if self.awarded:
            return await ctx.send("The Elf Hunt prizes are already out. Winners pick with `$elfhunt claim`.")
        ranked = logic.ranking(self.hunters)[:logic.PRIZE_PLACES]
        if not ranked:
            return await ctx.send("Nobody has found an elf yet, so there's nobody to award.")
        self.final = {uid: index + 1 for index, (uid, _h) in enumerate(ranked)}
        self.awarded, self.open = True, False
        await self._save_settings()
        lines = ["🏆 **The Elf Hunt is over!** Thanks to everyone who went looking. 🧝", ""]
        for uid, place in self.final.items():
            badge = MEDALS[place - 1] if place <= len(MEDALS) else f"**{place}.**"
            lines.append(f"{badge} <@{uid}> · **{self.hunters[uid].elves}** elves")
        lines += ["", "**Prizes**", *self._prize_lines(), "", "Winners: pick your prize with `$elfhunt claim`!"]
        text = "\n".join(lines)
        get = getattr(self.bot, "get_channel", None)
        channel = get(common.STATUS_CHANNEL_ID) if get and common.STATUS_CHANNEL_ID else None
        mentions = discord.AllowedMentions(users=True, roles=False, everyone=False)
        if channel is None or channel.id == getattr(ctx.channel, "id", None):
            return await ctx.send(text, allowed_mentions=mentions)
        try:
            await channel.send(text, allowed_mentions=mentions)
        except discord.HTTPException:
            log.warning("Elf Hunt: could not post the results", exc_info=True)
            return await ctx.send(text, allowed_mentions=mentions)
        await ctx.send(f"The Elf Hunt is closed and the top {len(self.final)} can now pick prizes. "
                       f"Results posted in {channel.mention}.")

    async def claim_prize(self, user_id: int, choice: str) -> str:
        """Grants a top-10 player's prize pick, once. Returns the reply."""
        place = self.final.get(user_id)
        if not self.awarded or place is None:
            return "Only the Elf Hunt top 10 get a prize, once the hunt is over."
        try:
            label, rewards = logic.prize_rewards(place, choice)
        except HuntError as error:
            return str(error)
        if user_id in self.prizes:
            return "You already picked your Elf Hunt prize."
        self.prizes[user_id] = choice  # held first, so a double press can't grant twice
        pool = getattr(self.bot, "pool", None)
        if common.TEST_MODE or pool is None:
            self.grant_log.append((user_id, list(rewards)))
        else:
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        fresh = await store.claim_elfhunt_prize(conn, user_id, place, choice, rewards)
            except store.NoCharacter:
                self.prizes.pop(user_id, None)
                return store.NO_CHARACTER
            except Exception:
                self.prizes.pop(user_id, None)
                log.exception("Elf Hunt: prize claim failed for %s", user_id)
                return "Something went wrong and nothing was taken. Try again in a moment."
            if not fresh:
                return "You already picked your Elf Hunt prize."
        snowflakes = rewards[0][1]
        return f"🎁 **#{place} in the Elf Hunt!** You got **{label}** and **{snowflakes:,}** snowflakes. Merry Christmas!"

    @elfhunt.command(name="claim", aliases=["prize"])
    @commands.guild_only()
    async def elfhunt_claim(self, ctx):
        """Top 10 only, after the hunt: pick your prize. Works through `$alt` for your alt."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        user_id = ctx.author.id
        if not self.awarded:
            return await ctx.send("Prizes go out when the Elf Hunt ends. Keep hunting!")
        place = self.final.get(user_id)
        if place is None:
            return await ctx.send("Only the Elf Hunt top 10 get a prize. Thanks for hunting! 🧝")
        if user_id in self.prizes:
            return await ctx.send("You already picked your Elf Hunt prize.")
        snowflakes, choices = logic.prize_tier(place)
        await ctx.send(
            f"🏆 {ctx.author.display_name}, you finished **#{place}**! You get **{snowflakes:,}** snowflakes. "
            "Pick your crates:",
            view=PrizeView(self, user_id, acting_ids(ctx), choices),
            allowed_mentions=discord.AllowedMentions.none(),
        )
