"""The Christmas shop: crates, a reset potion token and three Christmas profile themes, for snowflakes.

Part of the christmasevent cog. Replaces the old Wintersday $cs shop and does not sell the
Christmas class (no puzzle pieces). In test mode every tester has a pretend wallet and nothing
touches the database.
"""

import io
import logging

import discord
from discord.ext import commands

from utils.checks import is_gm

from .. import common
from ..common import can_play, denied_text
from .art import render_shop
from .logic import CATALOGUE, TEST_WALLET, THEME_ITEMS, Item, ShopError, TestWallet, find, quote, theme_item

log = logging.getLogger(__name__)

SHOP_FILENAME = "christmas-shop.png"
SHOP_COLOUR = 0xB81C26
THEME_SOURCE = "event:christmas_shop"


class ShopSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label=f"{item.number}. {item.name}",
                description=f"{item.price:,} snowflakes" + (" · profile theme" if item.kind == "theme" else ""),
                value=str(item.number),
                emoji="🎨" if item.kind == "theme" else "🎁",
            )
            for item in CATALOGUE
        ]
        super().__init__(placeholder="Buy something…", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("ChristmasShop")
        if cog is None:
            return await interaction.response.send_message("The Christmas shop is closed.", ephemeral=True)
        await cog.buy_from_menu(interaction, int(self.values[0]), self.view.owner_id)


class ShopView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.add_item(ShopSelect())


class ChristmasShop(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.wallet = TestWallet()

    # ---- balances and purchases -------------------------------------------

    async def _state(self, user_id: int):
        """(balance, owned Christmas theme keys, has a character)."""
        if common.TEST_MODE:
            return self.wallet.balance(user_id), set(self.wallet.owned(user_id)), True
        theme_keys = [item.target for item in CATALOGUE if item.kind == "theme"]
        async with self.bot.pool.acquire() as conn:
            balance = await conn.fetchval('SELECT snowflakes FROM profile WHERE "user" = $1;', user_id)
            if balance is None:
                return 0, set(), False
            rows = await conn.fetch(
                "SELECT theme_key FROM profile_theme_unlocks WHERE user_id = $1 AND theme_key = ANY($2::text[]);",
                user_id,
                theme_keys,
            )
        return int(balance or 0), {row["theme_key"] for row in rows}, True

    async def _purchase(self, user_id: int, item: Item, quantity: int) -> tuple:
        """Charges and grants in one transaction. Returns (cost, balance after). Raises ShopError."""
        if common.TEST_MODE:
            cost = self.wallet.buy(user_id, item, quantity)
            return cost, self.wallet.balance(user_id)
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                balance = await conn.fetchval('SELECT snowflakes FROM profile WHERE "user" = $1 FOR UPDATE;', user_id)
                if balance is None:
                    raise ShopError("You need a character before you can shop.")
                owned = set()
                if item.kind == "theme":
                    from cogs.profile.themes import THEMES

                    if item.target not in THEMES:
                        raise ShopError(f"{item.name} is not available right now.")
                    owned = {
                        row["theme_key"]
                        for row in await conn.fetch(
                            "SELECT theme_key FROM profile_theme_unlocks WHERE user_id = $1 AND theme_key = $2;",
                            user_id,
                            item.target,
                        )
                    }
                cost = quote(item, quantity, int(balance or 0), owned)
                await conn.execute('UPDATE profile SET snowflakes = snowflakes - $1 WHERE "user" = $2;', cost, user_id)
                if item.kind == "column":
                    # The column comes from the fixed catalogue, never from player input.
                    await conn.execute(f'UPDATE profile SET "{item.target}" = "{item.target}" + $1 WHERE "user" = $2;', quantity, user_id)
                else:
                    await conn.execute(
                        "INSERT INTO profile_theme_unlocks (user_id, theme_key, source) VALUES ($1, $2, $3) "
                        "ON CONFLICT (user_id, theme_key) DO NOTHING;",
                        user_id,
                        item.target,
                        THEME_SOURCE,
                    )
        log.info("Christmas shop: %s bought %s x%s for %s", user_id, item.name, quantity, cost)
        return cost, int(balance) - cost

    def _receipt(self, item: Item, quantity: int, cost: int, balance: int) -> str:
        what = f"**{item.name}**" + (f" x{quantity}" if quantity > 1 else "")
        if common.TEST_MODE:
            lines = [
                f"🧪 You test-bought {what} for **{cost:,}** snowflakes. Your test wallet has **{balance:,}** left.",
                "Nothing was given to you and no real snowflakes were spent.",
            ]
            if item.kind == "theme":
                lines.append(f"See it on your own card with `$cs preview {item.number}`.")
            return "\n".join(lines)
        lines = [f"You bought {what} for **{cost:,}** snowflakes. You have **{balance:,}** left."]
        if item.kind == "theme":
            lines.append(f"Preview it with `$prpg preview {item.target}` and equip it with `$prpg theme {item.target}`.")
        return "\n".join(lines)

    async def _shop_message(self, user: discord.abc.User):
        balance, owned, has_character = await self._state(user.id)
        description = (
            "Pick something from the menu, or type `$cs buy <number> [amount]`.\n"
            "Try a theme on your own card first with `$cs preview <number>`.\n"
            "Snowflakes come from adventures, the advent calendar, the present shelf and the Krampus finale. "
            "Themes are yours to keep."
        )
        if not has_character:
            description += "\n\nYou need a character before you can shop."
        if common.TEST_MODE:
            description += (
                f"\n\n🧪 **Test mode.** Everyone has a test wallet of {TEST_WALLET:,} snowflakes. "
                "Nothing is really bought. `$cs reset` refills yours."
            )
        embed = discord.Embed(title="🎁 The Christmas Shop", description=description, colour=SHOP_COLOUR)
        embed.set_image(url=f"attachment://{SHOP_FILENAME}")
        png = render_shop(balance, owned, user.display_name, common.TEST_MODE)
        return embed, discord.File(io.BytesIO(png), filename=SHOP_FILENAME)

    async def buy_from_menu(self, interaction: discord.Interaction, number: int, owner_id: int):
        if not can_play(interaction.channel_id, interaction.user):
            return await interaction.response.send_message(denied_text(), ephemeral=True)
        try:
            item = find(number)
            cost, balance = await self._purchase(interaction.user.id, item, 1)
        except ShopError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        receipt = self._receipt(item, 1, cost, balance)
        if interaction.user.id == owner_id:
            # The shop shows its opener's balance and themes, so refresh it for them.
            embed, file = await self._shop_message(interaction.user)
            await interaction.response.edit_message(embed=embed, attachments=[file], view=ShopView(owner_id))
            await interaction.followup.send(receipt, ephemeral=True)
        else:
            await interaction.response.send_message(receipt, ephemeral=True)

    # ---- commands ---------------------------------------------------------

    @commands.group(name="christmasshop", aliases=["cs", "xmasshop"], invoke_without_command=True)
    @commands.guild_only()
    async def shop(self, ctx):
        """Open the Christmas shop."""
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text())
        embed, file = await self._shop_message(ctx.author)
        await ctx.send(embed=embed, file=file, view=ShopView(ctx.author.id))

    @shop.command(name="buy")
    async def shop_buy(self, ctx, item: int, quantity: int = 1):
        """Buy an item by its number. Crates and potions can be bought up to 25 at a time."""
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text())
        try:
            chosen = find(item)
            cost, balance = await self._purchase(ctx.author.id, chosen, quantity)
        except ShopError as error:
            return await ctx.send(str(error))
        await ctx.send(self._receipt(chosen, quantity, cost, balance))

    @shop.command(name="preview", aliases=["tryon"])
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def shop_preview(self, ctx, *, choice: str):
        """Try a Christmas theme on your own card. Nothing is bought, granted or equipped."""
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text())
        item = theme_item(choice)
        if item is None:
            numbers = ", ".join(f"{item.number} ({item.name})" for item in THEME_ITEMS)
            return await ctx.send(f"Pick a theme to try on: {numbers}.")
        profile = self.bot.get_cog("Profile")
        if profile is None:
            return await ctx.send("Profile cards are unavailable right now. Try again in a moment.")
        # The Profile cog's event preview path: renders the card with this theme and saves nothing.
        await profile._send_profile_rpg(
            ctx,
            None,
            theme_key=item.target,
            gm_preview=True,
            preview_caption=f"Try-on: **{item.name}** on your card. Not bought, granted or equipped.",
        )

    @shop.command(name="reset")
    async def shop_reset(self, ctx):
        """[Test] Refill your test wallet and forget your test themes."""
        if not common.TEST_MODE:
            return await ctx.send("Resets are only for test mode.")
        if not can_play(ctx.channel.id, ctx.author):
            return await ctx.send(denied_text())
        self.wallet.reset(ctx.author.id)
        await ctx.send(f"Your test wallet is back to {TEST_WALLET:,} snowflakes.")

    @shop.command(name="log")
    @is_gm()
    async def shop_log(self, ctx):
        """[GM test] Show recent test purchases, latest first."""
        if not self.wallet.log:
            return await ctx.send("No test purchases yet.")
        lines = [f"<@{user_id}>: {name} x{quantity} for {cost:,}" for user_id, name, quantity, cost in self.wallet.log[-20:]]
        await ctx.send("\n".join(reversed(lines))[:1900], allowed_mentions=discord.AllowedMentions.none())
