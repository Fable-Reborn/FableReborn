"""Present grid on the holiday shelf: 25 presents, one open per player per hour, rare gold reveals.

Part of the christmasevent cog. Opening a present also counts as damage against Krampus.
"""

import io
import logging
import random
import time

import discord
from discord.ext import commands

from utils.checks import is_gm

from ..common import PLAY_CHANNEL_ID, PRESENT_DAMAGE, can_play, denied_text, icon_file
from ..shelf import render_shelf
from .logic import GRID_SIZE, PRESENT_COUNT, PresentRound, apply_open, open_error

log = logging.getLogger(__name__)

BOARD_FILENAME = "present-shelf.png"
GOLD_COLOUR = 0xF6C446
RED_COLOUR = 0xB81C26
BOARD_TITLE = "The Present Shelf"


def _header(round_: PresentRound) -> str:
    return f"{len(round_.opened)} / {PRESENT_COUNT} opened"


def _cells(round_: PresentRound) -> list:
    cells = []
    for index in range(PRESENT_COUNT):
        if index in round_.opened:
            _user, reveal = round_.opened[index]
            cells.append({"state": "open", "golden": reveal.golden, "contents": reveal.kind})
        else:
            cells.append({"state": "closed"})
    return cells


def _board_embed(round_: PresentRound) -> discord.Embed:
    if round_.is_full():
        description = "Every present is off the shelf. A fresh shelf is going out below."
    else:
        description = (
            "Pick a numbered present. Each player can open one every hour.\n"
            "Golden presents are rare. Each one you open also hits Krampus."
        )
    embed = discord.Embed(title=BOARD_TITLE, description=description, colour=RED_COLOUR)
    embed.set_image(url=f"attachment://{BOARD_FILENAME}")
    return embed


def _board_file(round_: PresentRound) -> discord.File:
    return discord.File(io.BytesIO(render_shelf(_cells(round_), _header(round_))), filename=BOARD_FILENAME)


class PresentButton(discord.ui.Button):
    def __init__(self, index: int, disabled: bool):
        super().__init__(
            label=str(index + 1),
            emoji="🎁",
            style=discord.ButtonStyle.danger,
            custom_id=f"christmas:present:{index}",
            row=index // GRID_SIZE,
            disabled=disabled,
        )
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasPresents")
        if cog is None:
            return await interaction.response.send_message("The present shelf is closed.", ephemeral=True)
        await cog.open_present(interaction, self.index)


class PresentGridView(discord.ui.View):
    def __init__(self, round_: PresentRound):
        super().__init__(timeout=None)
        for index in range(PRESENT_COUNT):
            self.add_item(PresentButton(index, disabled=index in round_.opened or round_.is_full()))


class ChristmasPresents(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # guild_id -> PresentRound. In memory only; a restart clears the shelf.
        self.rounds: dict[int, PresentRound] = {}
        # user_id -> time of their last open. Shared across rounds.
        self.last_open: dict[int, float] = {}
        # user_id -> presents opened, and golden presents found, across every shelf. For the leaderboard.
        self.opened_count: dict[int, int] = {}
        self.golden_count: dict[int, int] = {}
        self.rng = random.Random()

    async def open_present(self, interaction: discord.Interaction, index: int):
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        round_ = self.rounds.get(interaction.guild_id)
        if round_ is None:
            return await interaction.response.send_message("No present shelf is out right now.", ephemeral=True)

        now = time.time()
        error = open_error(round_, index, interaction.user.id, self.last_open, now)
        if error:
            return await interaction.response.send_message(error, ephemeral=True)

        reveal = apply_open(round_, index, interaction.user.id, self.last_open, now, self.rng)
        user_id = interaction.user.id
        self.opened_count[user_id] = self.opened_count.get(user_id, 0) + 1
        if reveal.golden:
            self.golden_count[user_id] = self.golden_count.get(user_id, 0) + 1
        await interaction.response.edit_message(
            embed=_board_embed(round_),
            attachments=[_board_file(round_)],
            view=PresentGridView(round_),
        )

        boss_note = ""
        boss = self.bot.get_cog("ChristmasBoss")
        if boss is not None:
            counted = boss.record_action(interaction.user.id, PRESENT_DAMAGE)
            if counted:
                boss_note = f"\n⚔️ Your present hit Krampus for **{counted}** damage."
            if reveal.kind == "krampus_shard":
                shards = boss.add_shard(interaction.user.id)
                boss_note += f"\n🔮 You hold **{shards}** Krampus shard{'s' if shards != 1 else ''}."

        title = f"✨ Golden present #{index + 1} ✨" if reveal.golden else f"🎁 Present #{index + 1}"
        embed = discord.Embed(
            title=title,
            description=f"**{reveal.title}**\n{reveal.text}{boss_note}",
            colour=GOLD_COLOUR if reveal.golden else RED_COLOUR,
        )
        embed.set_footer(text="Rewards show as placeholders until they are wired to the economy.")
        files = []
        icon = icon_file(reveal.kind)
        if icon is not None:
            embed.set_thumbnail(url=f"attachment://{icon[1]}")
            files.append(discord.File(icon[0], filename=icon[1]))
        await interaction.followup.send(embed=embed, files=files, ephemeral=True)

        # An empty shelf is restocked straight away, so play never waits on a GM.
        if round_.is_full() and self.rounds.get(interaction.guild_id) is round_:
            fresh = PresentRound()
            self.rounds[interaction.guild_id] = fresh
            await interaction.channel.send(
                "🎄 A fresh shelf of presents is out!",
                embed=_board_embed(fresh),
                file=_board_file(fresh),
                view=PresentGridView(fresh),
            )

    @commands.group(name="presents", invoke_without_command=True)
    @commands.guild_only()
    async def presents(self, ctx):
        """Show how many presents are open."""
        round_ = self.rounds.get(ctx.guild.id)
        if round_ is None:
            return await ctx.send("No present shelf is out right now. A GM can start one with `presents open`.")
        await ctx.send(f"The present shelf is out: {_header(round_)}.")

    @presents.command(name="open")
    @is_gm()
    async def presents_open(self, ctx):
        """[GM] Put the first shelf of 25 presents out in the event channel. It restocks itself after that."""
        if ctx.channel.id != PLAY_CHANNEL_ID:
            return await ctx.send(f"Put the shelf out in <#{PLAY_CHANNEL_ID}>, where players can open presents.")
        existing = self.rounds.get(ctx.guild.id)
        if existing is not None and not existing.is_full():
            return await ctx.send("A present shelf is already out in this server.")
        round_ = PresentRound()
        self.rounds[ctx.guild.id] = round_
        await ctx.send(embed=_board_embed(round_), file=_board_file(round_), view=PresentGridView(round_))

    @presents.command(name="close")
    @is_gm()
    async def presents_close(self, ctx):
        """[GM] Take the shelf down and stop restocking. Buttons on old boards stop working."""
        if self.rounds.pop(ctx.guild.id, None) is None:
            return await ctx.send("No present shelf is out right now.")
        await ctx.send("The present shelf is closed.")
