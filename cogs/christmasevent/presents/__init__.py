"""Present shelf: every player has their own shelf of 25 presents and opens one an hour.

Part of the christmasevent cog. Opening a present also counts as damage against Krampus. When a
player opens the last present on their shelf, a fresh one is put out for them.

Each player's shelf, cooldown, coal, ornaments and counts are saved to christmas_presents after
every open, in the same transaction as the reward, so a restart loses nothing.
"""

import io
import logging
import random
import time

import discord
from discord.ext import commands

from .. import common, store
from ..common import PRESENT_DAMAGE, acting_ids, ctx_can_play, denied_text, icon_file, owner_check
from ..shelf import render_shelf
from .logic import (
    COOLDOWN_SECONDS,
    GOLD_REWARDS,
    GRID_SIZE,
    PRESENT_COUNT,
    PRESENT_SNOWFLAKES,
    RED_REWARDS,
    PresentRound,
    Reveal,
    apply_open,
    open_error,
)

log = logging.getLogger(__name__)

BOARD_FILENAME = "present-shelf.png"
GOLD_COLOUR = 0xF6C446
RED_COLOUR = 0xB81C26
BOARD_TITLE = "🎁 Your Present Shelf"

# What each reveal pays out. Coal, ornaments and shards are event items kept on the shelf / Krampus.
REAL_REWARDS = {
    "snowflakes": (("snowflakes", PRESENT_SNOWFLAKES),),
    "crate": (("crate:uncommon", 1),),
    "gold_fortune": (("crate:fortune", 1),),
    "gold_divine": (("crate:divine", 1),),
    "gold_legendary": (("crate:legendary", 1),),
}
REWARD_NOTES = {
    "crate": "An **Uncommon crate** was added to your crates.",
    "gold_fortune": "A **Fortune crate** was added to your crates.",
    "gold_divine": "A **Divine crate** was added to your crates.",
    "gold_legendary": "A **Legendary crate** was added to your crates.",
    "coal": "Coal is kept on your shelf. Trade it in at the Christmas shop (`$cs`).",
    "ornament": "A keepsake for your collection.",
}
_REVEALS = {row[0]: (row, False) for row in RED_REWARDS} | {row[0]: (row, True) for row in GOLD_REWARDS}


def _reveal_for(kind: str) -> Reveal:
    (row_kind, title, text, _weight), golden = _REVEALS[kind]
    return Reveal(kind=row_kind, golden=golden, title=title, text=text)


def _cells(round_: PresentRound) -> list:
    cells = []
    for index in range(PRESENT_COUNT):
        if index in round_.opened:
            _user, reveal = round_.opened[index]
            cells.append({"state": "open", "golden": reveal.golden, "contents": reveal.kind})
        else:
            cells.append({"state": "closed"})
    return cells


class PresentButton(discord.ui.Button):
    def __init__(self, index: int, disabled: bool):
        super().__init__(
            label=str(index + 1),
            emoji="🎁",
            style=discord.ButtonStyle.danger,
            row=index // GRID_SIZE,
            disabled=disabled,
        )
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasPresents")
        if cog is None:
            return await interaction.response.send_message("The present shelf is closed.", ephemeral=True)
        await cog.open_present(interaction, self.view.owner_id, self.index, self.view.serial, self.view.allowed)


class PresentGridView(discord.ui.View):
    """A player's own shelf. It opens presents for `owner_id`; only `allowed` can press it."""

    def __init__(self, round_: PresentRound, owner_id: int, allowed: frozenset, serial: int, cooling: bool):
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.allowed = allowed
        self.serial = serial
        for index in range(PRESENT_COUNT):
            self.add_item(PresentButton(index, disabled=index in round_.opened or cooling))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        problem = owner_check(interaction, self.allowed, "present shelf", "$presents")
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return False
        return True


class ChristmasPresents(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # user_id -> their shelf, and the shelf number (bumped on restock; buttons carry it).
        self.shelves: dict[int, PresentRound] = {}
        self.serials: dict[int, int] = {}
        # user_id -> time of their last open.
        self.last_open: dict[int, float] = {}
        # user_id -> presents opened, and golden presents found, all season. For the leaderboard.
        self.opened_count: dict[int, int] = {}
        self.golden_count: dict[int, int] = {}
        # user_id -> coal (spent in the shop) and ornaments (keepsakes).
        self.coal: dict[int, int] = {}
        self.ornaments: dict[int, int] = {}
        self.rng = random.Random()
        self.grant_log: list = []  # test mode: what would have been granted

    # ---- saved state -------------------------------------------------------

    async def cog_load(self):
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            log.warning("Christmas presents: no database pool, shelves are kept in memory only")
            return
        await store.create_tables(pool)
        for row in await store.load_presents(pool):
            data = row["data"]
            if isinstance(data, str):
                import json

                data = json.loads(data)
            self._restore(row["user_id"], data)
        log.info("Christmas presents: loaded %s shelves", len(self.shelves))

    def _dump(self, user_id: int) -> dict:
        shelf = self._shelf(user_id)
        return {
            "opened": {str(i): [rev.kind, rev.golden] for i, (_u, rev) in shelf.opened.items()},
            "streak": shelf.red_streak.get(user_id, 0),
            "serial": self.serials.get(user_id, 0),
            "last_open": self.last_open.get(user_id),
            "opened_count": self.opened_count.get(user_id, 0),
            "golden_count": self.golden_count.get(user_id, 0),
            "coal": self.coal.get(user_id, 0),
            "ornaments": self.ornaments.get(user_id, 0),
        }

    def _restore(self, user_id: int, data: dict) -> None:
        shelf = PresentRound()
        for index, (kind, _golden) in data.get("opened", {}).items():
            kind = "gold_legendary" if kind == "gold_crate" else kind  # the old single golden crate
            if kind in _REVEALS:
                shelf.opened[int(index)] = (user_id, _reveal_for(kind))
        shelf.red_streak[user_id] = data.get("streak", 0)
        self.shelves[user_id] = shelf
        self.serials[user_id] = data.get("serial", 0)
        if data.get("last_open") is not None:
            self.last_open[user_id] = float(data["last_open"])
        for name in ("opened_count", "golden_count", "coal", "ornaments"):
            if data.get(name):
                getattr(self, name)[user_id] = int(data[name])

    async def save(self, user_id: int, conn=None) -> None:
        """Saves one player's shelf. Pass `conn` to save inside the caller's transaction."""
        if common.TEST_MODE or getattr(self.bot, "pool", None) is None:
            return
        if conn is not None:
            return await store.save_presents(conn, user_id, self._dump(user_id))
        async with self.bot.pool.acquire() as conn:
            await store.save_presents(conn, user_id, self._dump(user_id))

    # ---- shelf ---------------------------------------------------------------

    def _shelf(self, user_id: int) -> PresentRound:
        if user_id not in self.shelves:
            self.shelves[user_id] = PresentRound()
        return self.shelves[user_id]

    def _cooldown_left(self, user_id: int) -> int:
        previous = self.last_open.get(user_id)
        if previous is None:
            return 0
        return max(0, int(COOLDOWN_SECONDS - (time.time() - previous)))

    def _board(self, user_id: int, allowed: frozenset, name: str = ""):
        shelf = self._shelf(user_id)
        wait = self._cooldown_left(user_id)
        if wait:
            minutes = wait // 60 + 1
            status = f"⏳ Your next present is ready in about **{minutes} min**."
        else:
            status = "🎁 A present is ready! Pick a number."
        counts = (
            f"Opened this season: **{self.opened_count.get(user_id, 0)}** · "
            f"Golden: **{self.golden_count.get(user_id, 0)}** · "
            f"Coal: **{self.coal.get(user_id, 0)}** · Ornaments: **{self.ornaments.get(user_id, 0)}**"
        )
        description = (
            f"{status}\n"
            "You can open one present an hour. Golden presents are rare, and every present hits Krampus. "
            "When your shelf is empty, a fresh one is put out.\n\n"
            f"{counts}"
        )
        if common.TEST_MODE:
            description += "\n\n🧪 **Test mode.** Nothing is granted."
        title = BOARD_TITLE if not name else f"🎁 {name}'s Present Shelf"
        embed = discord.Embed(title=title, description=description, colour=RED_COLOUR)
        embed.set_image(url=f"attachment://{BOARD_FILENAME}")
        header = f"{len(shelf.opened)} / {PRESENT_COUNT} opened"
        file = discord.File(io.BytesIO(render_shelf(_cells(shelf), header)), filename=BOARD_FILENAME)
        view = PresentGridView(shelf, user_id, allowed, self.serials.get(user_id, 0), cooling=bool(wait))
        return embed, file, view

    async def _take(self, user_id: int, index: int, serial: int | None = None):
        """Opens present `index` on `user_id`'s shelf and pays it out.

        Returns (error, reveal); error is None on success. The open is recorded before anything waits,
        so a double press cannot open two presents. If the payout fails, the open is undone.
        """
        shelf = self._shelf(user_id)
        if serial is not None and serial != self.serials.get(user_id, 0):
            return "That shelf is gone. Open your current one with `$presents`.", None
        now = time.time()
        error = open_error(shelf, index, user_id, self.last_open, now)
        if error:
            return error, None
        before = (self.last_open.get(user_id), shelf.red_streak.get(user_id, 0))
        reveal = apply_open(shelf, index, user_id, self.last_open, now, self.rng)
        try:
            await self._pay(user_id, reveal)
        except Exception as exc:
            shelf.opened.pop(index, None)
            if before[0] is None:
                self.last_open.pop(user_id, None)
            else:
                self.last_open[user_id] = before[0]
            shelf.red_streak[user_id] = before[1]
            if isinstance(exc, store.NoCharacter):
                return store.NO_CHARACTER, None
            log.exception("Christmas presents: payout failed for %s", user_id)
            return "Something went wrong opening that present. It is still on your shelf; try again in a moment.", None
        return None, reveal

    async def _pay(self, user_id: int, reveal: Reveal) -> None:
        """Counts the open and grants what was inside, then saves the shelf (one transaction live)."""
        self.opened_count[user_id] = self.opened_count.get(user_id, 0) + 1
        if reveal.golden:
            self.golden_count[user_id] = self.golden_count.get(user_id, 0) + 1
        if reveal.kind == "coal":
            self.coal[user_id] = self.coal.get(user_id, 0) + 1
        elif reveal.kind == "ornament":
            self.ornaments[user_id] = self.ornaments.get(user_id, 0) + 1
        rewards = REAL_REWARDS.get(reveal.kind, ())
        shelf = self._shelf(user_id)
        restock = shelf.is_full()
        if restock:
            self.shelves[user_id] = PresentRound(red_streak={user_id: shelf.red_streak.get(user_id, 0)})
            self.serials[user_id] = self.serials.get(user_id, 0) + 1
        try:
            if common.TEST_MODE or getattr(self.bot, "pool", None) is None:
                if rewards:
                    self.grant_log.append((user_id, rewards))
                return
            async with self.bot.pool.acquire() as conn:
                async with conn.transaction():
                    if not await store.has_character(conn, user_id):
                        raise store.NoCharacter()
                    await store.grant_all(conn, user_id, rewards)
                    await self.save(user_id, conn)
        except Exception:
            # Undo the counts so the caller's rollback leaves everything as it was.
            self.opened_count[user_id] -= 1
            if reveal.golden:
                self.golden_count[user_id] -= 1
            if reveal.kind == "coal":
                self.coal[user_id] -= 1
            elif reveal.kind == "ornament":
                self.ornaments[user_id] -= 1
            if restock:
                self.shelves[user_id] = shelf
                self.serials[user_id] -= 1
            raise

    async def _reveal_message(self, user_id: int, index: int, reveal: Reveal) -> tuple:
        """(embed, files) telling the player what was inside. Also records the Krampus hit."""
        boss_note = ""
        boss = self.bot.get_cog("ChristmasBoss") if self.bot is not None else None
        if boss is not None:
            boss_note = await boss.hit_note(user_id, PRESENT_DAMAGE)
            if reveal.kind == "krampus_shard":
                shards = boss.add_shard(user_id)
                boss_note += f"\n🔮 You hold **{shards}** Krampus shard{'s' if shards != 1 else ''}."
        extra = REWARD_NOTES.get(reveal.kind, "")
        if reveal.kind == "coal":
            extra += f" You have **{self.coal.get(user_id, 0)}** coal."
        title = f"✨ Golden present #{index + 1} ✨" if reveal.golden else f"🎁 Present #{index + 1}"
        embed = discord.Embed(
            title=title,
            description=f"**{reveal.title}**\n{reveal.text}" + (f"\n{extra}" if extra else "") + boss_note,
            colour=GOLD_COLOUR if reveal.golden else RED_COLOUR,
        )
        if common.TEST_MODE:
            embed.set_footer(text="Test mode: nothing is granted.")
        files = []
        icon = icon_file(reveal.kind)
        if icon is not None:
            embed.set_thumbnail(url=f"attachment://{icon[1]}")
            files.append(discord.File(icon[0], filename=icon[1]))
        return embed, files

    # ---- interactions ----------------------------------------------------------

    async def open_present(self, interaction: discord.Interaction, owner_id: int, index: int, serial: int, allowed: frozenset):
        """A button on someone's own shelf (the view already checked who pressed it)."""
        error, reveal = await self._take(owner_id, index, serial)
        if error:
            return await interaction.response.send_message(error, ephemeral=True)
        embed, file, view = self._board(owner_id, allowed)
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
        result, files = await self._reveal_message(owner_id, index, reveal)
        await interaction.followup.send(embed=result, files=files, ephemeral=True)

    # ---- commands ---------------------------------------------------------------

    @commands.group(name="presents", aliases=["present", "shelf"], invoke_without_command=True)
    async def presents(self, ctx):
        """Open your own present shelf. One present an hour; every present hits Krampus."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        embed, file, view = self._board(ctx.author.id, acting_ids(ctx), getattr(ctx.author, "display_name", ""))
        await ctx.send(embed=embed, file=file, view=view)

    @presents.command(name="pick", aliases=["open"])
    async def presents_pick(self, ctx, number: int):
        """Open present <number> (1-25) on your shelf. Works through `$alt` for your linked alt."""
        if not ctx_can_play(ctx):
            return await ctx.send(denied_text())
        error, reveal = await self._take(ctx.author.id, number - 1)
        if error:
            return await ctx.send(error)
        embed, files = await self._reveal_message(ctx.author.id, number - 1, reveal)
        await ctx.send(
            f"{ctx.author.mention} opened present #{number}.",
            embed=embed,
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )
