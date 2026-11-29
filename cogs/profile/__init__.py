"""
The IdleRPG Discord Bot
Copyright (C) 2018-2021 Diniboy and Gelbpunkt
Copyright (C) 2023-2024 Lunar (PrototypeX37)

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""
import asyncio
import logging
import math
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
import json
from pathlib import Path

import discord
import io
from io import BytesIO

from discord import Embed
from discord.ext import commands

from classes.ascension import ASCENSION_TABLE_NAME, get_ascension_mantle
from utils.ascension import consume_ascension_potion, ensure_ascension_potions
from classes import dragonkin
from classes.badges import Badge
from classes.bot import Bot
from classes.classes import from_string as class_from_string
from classes.context import Context
from classes.converters import IntFromTo, MemberWithCharacter, UserWithCharacter
from classes.endgame import apply_item_progression_bonus, soulbound_level_from_xp
from classes.equipment.repository import equip_item, fetch_loadout, unequip_item
from classes.items import ALL_ITEM_TYPES, ItemType
from cogs.adventure import ADVENTURE_NAMES
from cogs.help import chunks
from cogs.shard_communication import user_on_cooldown as user_cooldown
from cogs.profilecustomization import ProfileCustomization
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from utils import checks, colors, elixirs, random
from utils.april_fools import get_pet_display_name, mask_pet_record_for_display
from utils import misc as rpgtools
from utils.checks import is_gm
from utils.i18n import _, locale_doc
from utils.okapi import RenderError, render_profile_classic, render_profile_v2
from utils.okapi import CLASSES as OKAPI_CLASS_ASSETS
from .themes import THEMES, resolve_theme, theme_font, theme_background, add_theme_banner, draw_ornament, render_transcendent, render_fable, render_wishlight
from .theme_contract import is_contract_alias, start_trade_in
from .theme_picker import ProfileThemePicker
from .supporter_pills import draw_supporter_pills, pills_for
from .theme_unlocks import ThemeLocked, ensure_theme_schema, sync_theme_unlocks, save_theme, grant_theme, grant_random_theme, theme_drop_message
from .themes import ASSET_ROOT as THEME_ASSET_ROOT

JURY_COSMETIC_TITLE = "Favored by the Seven"

# Keep the payload allowlist in sync with the renderer's actual cast assets.
OKAPI_CLASS_ICONS = frozenset(OKAPI_CLASS_ASSETS)


def okapi_class_icons(classes) -> list[str]:
    """Clamp class icons to what okapi can render, padded to the 2 it indexes."""
    icons = [
        c.get_class_line_name().lower() if c else "none" for c in (classes or [])
    ]
    icons = [icon if icon in OKAPI_CLASS_ICONS else "none" for icon in icons]
    return (icons + ["none", "none"])[:2]



import discord
from discord.ext import commands


class MentionOrUserId(commands.Converter):
    """Only a mention or a raw user ID, so a theme name is never read as a username."""

    async def convert(self, ctx, argument):
        match = re.fullmatch(r"<@!?(\d{15,20})>|(\d{15,20})", argument.strip())
        if match is None:
            raise commands.BadArgument(f"{argument!r} is not a mention or user ID.")
        return discord.Object(id=int(match.group(1) or match.group(2)))


_log = logging.getLogger(__name__)
ARMORY_OWNER_ONLY = "This armory isn't yours."


def armory_item_still_listed(pages, armory_key: str) -> bool:
    for page in pages or []:
        for item in page:
            key = item.get("armory_key") or f"weapon:{item['id']}"
            if key == armory_key:
                return True
    return False


def resolve_armory_invoke_outcome(*, succeeded: bool, still_owned: bool | None) -> bool:
    """Treat merch/sell as done if Discord failed after the item already left inventory."""
    if succeeded:
        return True
    if still_owned is False:
        return True
    return False


def invoke_callback_succeeded(result) -> bool:
    """Commands return False on a handled failure; None or a Message means they finished."""
    return result is not False


def _armory_owner_ids(ctx) -> set[int]:
    allowed = {int(ctx.author.id)}
    alt_invoker_id = getattr(ctx, "alt_invoker_id", None)
    if alt_invoker_id is not None:
        allowed.add(int(alt_invoker_id))
    return allowed


async def _require_armory_owner(ctx, interaction: discord.Interaction, message: str = ARMORY_OWNER_ONLY) -> bool:
    if int(interaction.user.id) in _armory_owner_ids(ctx):
        return True
    if not interaction.response.is_done():
        await interaction.response.send_message(message, ephemeral=True)
    return False


ARMORY_GEAR_FILTER_OPTIONS = (
    ("line:guardian", "Aegis (Guardian)", "🛡️"),
    ("line:slayer", "Razor (Slayer)", "⚔️"),
    ("line:vanguard", "Oath (Vanguard)", "⚖️"),
    ("slot:head", "Helm", None),
    ("slot:chest", "Cuirass", None),
    ("slot:legs", "Greaves", None),
    ("slot:feet", "Sabatons", None),
    ("rarity:common", "Common", "⚪"),
    ("rarity:uncommon", "Uncommon", "🟢"),
    ("rarity:rare", "Rare", "🔵"),
    ("rarity:magic", "Magic", "🟣"),
    ("rarity:legendary", "Legendary", "🟡"),
    ("enchant:any", "Has enchantment", "✨"),
)


ARMORY_SEARCH_MAX = 40


def armory_clean_search(query) -> str:
    """Lowercase, single spaces, at most ARMORY_SEARCH_MAX characters. Empty means no search."""
    return " ".join(str(query or "").lower().split())[:ARMORY_SEARCH_MAX]


def armory_name_matches(item, query) -> bool:
    """Weapon name search. Plain text matches anywhere in the name, type, or element.

    `*` (any run of letters) and `?` (one letter) work as wildcards, so `*blade`
    finds names ending in blade and `fire*` finds names starting with fire.
    """
    query = armory_clean_search(query)
    if not query:
        return True
    haystack = [
        str(item.get(key) or "").lower()
        for key in ("name", "original_name", "type", "element")
        if item.get(key)
    ]
    if "*" in query or "?" in query:
        import fnmatch

        pattern = query.replace("[", "[[]")
        return any(fnmatch.fnmatchcase(text, pattern) for text in haystack)
    return any(query in text for text in haystack)


def armory_item_has_enchantment(item) -> bool:
    if "has_enchantment" in item:
        return bool(item["has_enchantment"])
    text = str(item.get("enchantments") or "").strip().lower()
    return text not in {"", "none", "no enchantment"}


def armory_item_matches_gear_filters(item, filters) -> bool:
    """Shop-style AND across groups, OR within a group. `enchant:any` keeps enchanted pieces."""
    if not filters:
        return True
    lines = {value.split(":", 1)[1] for value in filters if value.startswith("line:")}
    slots = {value.split(":", 1)[1] for value in filters if value.startswith("slot:")}
    rarities = {value.split(":", 1)[1] for value in filters if value.startswith("rarity:")}
    archetype = str(item.get("archetype") or item.get("element") or "").lower()
    slot = str(item.get("slot") or "").lower()
    rarity = str(item.get("rarity") or "").lower()
    if lines and archetype not in lines:
        return False
    if slots and slot not in slots:
        return False
    if rarities and rarity not in rarities:
        return False
    if "enchant:any" in filters and not armory_item_has_enchantment(item):
        return False
    return True


def armory_sort_equipped_first(items, *, catalog: str, filters) -> list:
    """Gear tab with no filter: worn pieces lead, the chosen sort order is kept after them."""
    if catalog != "armor" or filters:
        return list(items)
    return sorted(items, key=lambda item: not item.get("equipped"))


def armory_gear_filter_labels(filters) -> str:
    if not filters:
        return "All armor"
    labels = [label for value, label, _emoji in ARMORY_GEAR_FILTER_OPTIONS if value in filters]
    return " · ".join(labels) or "All armor"


def armory_salvage_prompt(item, materials_text: str) -> str:
    """Confirmation text for salvaging a Gear tab piece. Lists what is lost."""
    lines = [
        f"**Salvage {item['name']}** (ID `{item['id']}`)?",
        f"You will recover about: {materials_text}.",
        "The piece is destroyed. This cannot be undone.",
    ]
    refinement = int(item.get("refinement") or 0)
    if refinement > 0:
        lines.append(f"Its +{refinement} temper is lost. Materials spent tempering are not returned.")
    if item.get("fully_rolled"):
        lines.append("It is a fully rolled discovery. Crafting cannot make another one like it.")
    return "\n".join(lines)


def armory_salvage_result(status: str, result) -> str:
    """Player-facing message for each `salvage_piece` outcome."""
    if status == "salvaged" and result:
        return f"You break down **{result['name']}** and recover {result['materials_text']}."
    if status == "listed":
        return "Take it off the gear shop before salvaging it."
    if status == "locked":
        return "That piece is locked. Unlock it first if you really want to salvage it."
    if status == "equipped":
        return "You are wearing that piece. Take it off before salvaging it."
    if status == "closed":
        return "The armory is closed on this realm."
    return "You no longer own that piece. Your armory was refreshed."


def armory_salvage_blocker(item) -> str | None:
    """Fast refusal from the menu's copy of the piece. The database still re-checks."""
    if item.get("locked"):
        return "locked"
    if item.get("equipped"):
        return "equipped"
    return None


class ArmoryFilterModal(discord.ui.Modal, title="Filter Armory"):
    item_type = discord.ui.TextInput(
        label="Item type",
        default="All",
        placeholder="All, Armor, Helm, Cuirass, Greaves, Sabatons, Sword...",
        max_length=30,
    )
    lowest = discord.ui.TextInput(label="Minimum total stat", default="0", max_length=4)
    highest = discord.ui.TextInput(label="Maximum total stat", default="201", max_length=4)
    search = discord.ui.TextInput(
        label="Name search (optional)",
        required=False,
        placeholder="dragon, *blade, fire*  (* and ? are wildcards)",
        max_length=40,
    )

    def __init__(self, armory_view: "ArmoryPaginatorView"):
        super().__init__()
        self.armory_view = armory_view
        if armory_view.search:
            self.search.default = armory_view.search

    async def on_submit(self, interaction: discord.Interaction):
        if not await _require_armory_owner(self.armory_view.ctx, interaction):
            return
        try:
            low = int(str(self.lowest.value))
            high = int(str(self.highest.value))
        except ValueError:
            return await interaction.response.send_message("Stat limits must be whole numbers.", ephemeral=True)
        if low < 0 or high < low or high > 201:
            return await interaction.response.send_message(
                "Use a range between 0 and 201, with maximum at least minimum.", ephemeral=True
            )
        command = self.armory_view.ctx.bot.get_command("armory")
        await interaction.response.defer()
        await self.armory_view.ctx.invoke(
            command,
            itemtype=str(self.item_type.value).strip() or "All",
            lowest=low,
            highest=high,
            search=armory_clean_search(self.search.value) or None,
        )


class ArmoryMarketModal(discord.ui.Modal, title="List Item on Market"):
    price = discord.ui.TextInput(label="Listing price", placeholder="1 to 100000000", max_length=9)

    def __init__(self, armory_view: "ArmoryPaginatorView", item_id: int):
        super().__init__()
        self.armory_view = armory_view
        self.item_id = item_id

    async def on_submit(self, interaction: discord.Interaction):
        if not await _require_armory_owner(self.armory_view.ctx, interaction):
            return
        try:
            price = int(str(self.price.value))
        except ValueError:
            return await interaction.response.send_message("Price must be a whole number.", ephemeral=True)
        if price < 1 or price > 100_000_000:
            return await interaction.response.send_message("Price must be from 1 to 100,000,000.", ephemeral=True)
        command = self.armory_view.ctx.bot.get_command("sell")
        await interaction.response.defer()
        try:
            await self.armory_view.ctx.invoke(command, itemid=self.item_id, price=price)
        except discord.HTTPException:
            _log.exception("Armory market listing Discord send failed for item %s", self.item_id)
        await self.armory_view.refresh_from_db()
        await self.armory_view.redraw_message()


class ArmoryItemSelect(discord.ui.Select):
    def __init__(self, armory_view: "ArmoryPaginatorView"):
        items = armory_view.pages[armory_view.current_page]
        options = []
        for item in items:
            status = []
            if item.get("equipped"):
                status.append("Equipped")
            if item.get("locked"):
                status.append("Locked")
            if item.get("bound"):
                status.append("Bound")
            key = item.get("armory_key") or f"weapon:{item['id']}"
            if item.get("armory_kind") == "armor":
                enchantments = item.get("enchantments") or "No enchantment"
                description = (
                    f"{item.get('type', 'Armor')} • {item.get('rarity', 'Common')} • "
                    f"{item.get('element', 'Armor')} • {enchantments} • Quality {item.get('value', 0)}"
                )
            else:
                stat = float(item.get("sort_stat", 0) or 0)
                if not stat:
                    stat = float(item.get("damage", 0) or 0) + float(item.get("armor", 0) or 0)
                description = f"{item.get('type', 'Item')} • Stat {stat:g}"
            if status:
                description += f" • {', '.join(status)}"
            options.append(
                discord.SelectOption(
                    label=f"{item['name']} (ID {item['id']})"[:100],
                    value=key,
                    description=description[:100],
                    default=key == armory_view.selected_item_id,
                )
            )
        row = 3 if armory_view.catalog == "armor" else 2
        super().__init__(placeholder="Select an item for actions", options=options, row=row)
        self.armory_view = armory_view

    async def callback(self, interaction):
        if not await _require_armory_owner(self.armory_view.ctx, interaction):
            return
        self.armory_view.selected_item_id = self.values[0]
        self.armory_view.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.armory_view.embeds[self.armory_view.current_page],
            view=self.armory_view,
        )


class ArmoryActionSelect(discord.ui.Select):
    def __init__(self, armory_view: "ArmoryPaginatorView"):
        item = armory_view.selected_item()
        equipped = bool(item and item.get("equipped"))
        locked = bool(item and item.get("locked"))
        if item and item.get("armory_kind") == "armor":
            options = [
                discord.SelectOption(label="Unequip" if equipped else "Equip", value="unequip" if equipped else "equip", emoji="⚔️"),
                discord.SelectOption(
                    label="Unlock" if locked else "Lock",
                    value="armor_unlock" if locked else "armor_lock",
                    emoji="🔓" if locked else "🔒",
                    description=(
                        "Allow salvage, selling, giving, and trading again"
                        if locked
                        else "Protect from salvage, selling, giving, and trading"
                    ),
                ),
                discord.SelectOption(label="Compare with Equipped", value="compare", emoji="📊"),
                discord.SelectOption(
                    label="Salvage",
                    value="salvage",
                    emoji="🔨",
                    description=(
                        "Locked: unlock it first"
                        if locked
                        else "Worn: take it off first"
                        if equipped
                        else "Break down into materials. Asks first."
                    ),
                ),
            ]
        else:
            options = [
                discord.SelectOption(label="Unequip" if equipped else "Equip", value="unequip" if equipped else "equip", emoji="⚔️"),
                discord.SelectOption(label="Unlock" if locked else "Lock", value="unlock" if locked else "lock", emoji="🔒"),
                discord.SelectOption(label="Compare with Equipped", value="compare", emoji="📊"),
                discord.SelectOption(
                    label="Sell to Merchant",
                    value="merchant",
                    emoji="💰",
                    description="Requires confirmation before the item is destroyed",
                ),
                discord.SelectOption(label="List on Player Market", value="market", emoji="🏷️"),
            ]
        super().__init__(
            placeholder="Choose an action for the selected item",
            options=options,
            disabled=item is None,
            row=4 if armory_view.catalog == "armor" else 3,
        )
        self.armory_view = armory_view

    async def callback(self, interaction):
        view = self.armory_view
        if not await _require_armory_owner(view.ctx, interaction):
            return
        item = view.selected_item()
        if item is None:
            return await interaction.response.send_message("Select an item first.", ephemeral=True)
        action = self.values[0]
        item_id = int(item["id"])
        if item.get("armory_kind") == "armor":
            return await view.handle_armor_action(interaction, item, action)
        if action == "market":
            return await interaction.response.send_modal(ArmoryMarketModal(view, item_id))
        if action == "compare":
            async with view.ctx.bot.pool.acquire() as conn:
                equipped = await conn.fetchrow(
                    """
                    SELECT ai.*, i.equipped, i.locked
                    FROM allitems ai JOIN inventory i ON i.item=ai.id
                    WHERE ai.owner=$1 AND i.equipped=TRUE AND ai.id<>$2
                    ORDER BY (ai.damage+ai.armor) DESC LIMIT 1;
                    """,
                    view.ctx.author.id,
                    item_id,
                )
            selected_stat = float(item.get("damage", 0) or 0) + float(item.get("armor", 0) or 0)
            embed = discord.Embed(title=f"Compare: {item['name']}", color=discord.Color.blurple())
            embed.add_field(
                name="Selected",
                value=f"Damage {item.get('damage', 0)}\nArmor {item.get('armor', 0)}\nTotal {selected_stat:g}",
            )
            if equipped:
                equipped_stat = float(equipped.get("damage", 0) or 0) + float(equipped.get("armor", 0) or 0)
                embed.add_field(
                    name=f"Equipped: {equipped['name']}",
                    value=f"Damage {equipped.get('damage', 0)}\nArmor {equipped.get('armor', 0)}\nTotal {equipped_stat:g}\nDifference {selected_stat - equipped_stat:+g}",
                )
            else:
                embed.add_field(name="Equipped", value="No other equipped item was found.")
            return await interaction.response.send_message(embed=embed, ephemeral=True)

        command_name = {
            "equip": "equip",
            "unequip": "unequip",
            "lock": "weaponlock",
            "unlock": "weaponunlock",
            "merchant": "merchant",
        }[action]
        command = view.ctx.bot.get_command(command_name)
        previous_key = item.get("armory_key") or f"weapon:{item['id']}"
        await interaction.response.defer()
        if action == "merchant":
            ok, message = await view.invoke_command(command, item_id)
        else:
            ok, message = await view.invoke_command(command, itemid=item_id)
        await view.refresh_from_db()
        still_owned = armory_item_still_listed(view.pages, previous_key)
        if resolve_armory_invoke_outcome(succeeded=ok, still_owned=still_owned):
            await view.redraw_message()
            if not ok:
                await interaction.followup.send(
                    "That action finished. Your armory was refreshed.",
                    ephemeral=True,
                )
            return
        await interaction.followup.send(message, ephemeral=True)
        await view.redraw_message()


class ArmorySortSelect(discord.ui.Select):
    def __init__(self, armory_view: "ArmoryPaginatorView"):
        options = [
            discord.SelectOption(label="Strongest First", value="strength", default=armory_view.sort_mode == "strength"),
            discord.SelectOption(label="Highest Value", value="value", default=armory_view.sort_mode == "value"),
            discord.SelectOption(label="Name", value="name", default=armory_view.sort_mode == "name"),
            discord.SelectOption(label="Newest ID", value="newest", default=armory_view.sort_mode == "newest"),
        ]
        super().__init__(placeholder="Sort armory", options=options, row=4)
        self.armory_view = armory_view

    async def callback(self, interaction):
        if not await _require_armory_owner(self.armory_view.ctx, interaction):
            return
        self.armory_view.apply_sort(self.values[0])
        self.armory_view.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.armory_view.embeds[self.armory_view.current_page],
            view=self.armory_view,
        )


class ArmoryGearFilterSelect(discord.ui.Select):
    """Same multi-pick as `$gear shop`, without listings or enchantments."""

    def __init__(self, armory_view: "ArmoryPaginatorView"):
        options = []
        for value, label, emoji in ARMORY_GEAR_FILTER_OPTIONS:
            kwargs = {
                "label": label,
                "value": value,
                "default": value in armory_view.gear_filters,
            }
            if emoji:
                kwargs["emoji"] = emoji
            options.append(discord.SelectOption(**kwargs))
        super().__init__(
            placeholder="Filter by line, rarity, or slot",
            min_values=0,
            max_values=len(options),
            options=options,
            row=2,
        )
        self.armory_view = armory_view

    async def callback(self, interaction):
        if not await _require_armory_owner(self.armory_view.ctx, interaction):
            return
        self.armory_view.gear_filters = set(self.values)
        self.armory_view.rebuild_armor_pages()
        self.armory_view.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.armory_view.embeds[self.armory_view.current_page],
            view=self.armory_view,
        )


def _armory_material_text(amounts: dict) -> str:
    from classes.equipment.definitions import MATERIALS, format_material

    parts = [
        format_material(material_id, amount)
        for material_id, amount in (amounts or {}).items()
        if int(amount) > 0 and material_id in MATERIALS
    ]
    return ", ".join(parts) or "nothing"


class ArmorySalvageConfirmView(discord.ui.View):
    """One-shot Salvage / Cancel prompt for a Gear tab piece."""

    def __init__(self, armory_view: "ArmoryPaginatorView", item_id: int):
        super().__init__(timeout=45)
        self.armory_view = armory_view
        self.item_id = int(item_id)
        self.used = False

    async def interaction_check(self, interaction):
        return await _require_armory_owner(
            self.armory_view.ctx, interaction, "This confirmation is not yours."
        )

    @discord.ui.button(label="Salvage", style=discord.ButtonStyle.danger, emoji="🔨")
    async def confirm(self, interaction, button):
        if self.used:
            return await interaction.response.send_message("Already handled.", ephemeral=True)
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Salvaging…", view=None)
        try:
            message = await self.armory_view.salvage_armor(self.item_id)
        except Exception:
            _log.exception("Armory salvage failed for piece %s", self.item_id)
            message = "Salvage failed. Nothing was changed."
        await interaction.edit_original_response(content=message)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Salvage cancelled.", view=None)


class ArmorySalvageAllConfirmView(discord.ui.View):
    """One-shot Salvage All / Cancel prompt. The database re-checks every piece."""

    def __init__(self, armory_view: "ArmoryPaginatorView", item_ids):
        super().__init__(timeout=60)
        self.armory_view = armory_view
        self.item_ids = [int(value) for value in item_ids]
        self.used = False

    async def interaction_check(self, interaction):
        return await _require_armory_owner(
            self.armory_view.ctx, interaction, "This confirmation is not yours."
        )

    @discord.ui.button(label="Salvage All", style=discord.ButtonStyle.danger, emoji="🔨")
    async def confirm(self, interaction, button):
        if self.used:
            return await interaction.response.send_message("Already handled.", ephemeral=True)
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Salvaging…", view=None)
        try:
            message = await self.armory_view.salvage_all_armor(self.item_ids)
        except Exception:
            _log.exception("Armory Salvage All failed")
            message = "Salvage All failed. Nothing was changed."
        await interaction.edit_original_response(content=message)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Salvage All cancelled.", view=None)


class ArmoryPaginatorView(discord.ui.View):
    def __init__(
        self,
        ctx: commands.Context,
        cog,
        pages: list[list[dict]],
        embeds: list[discord.Embed],
        timeout: float = 180.0,
        catalog: str = "weapons",
        lowest: int = 0,
        highest: int = 201,
        itemtype: str = "All",
        armor_slot: str | None = None,
        search: str | None = None,
    ):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.cog = cog
        self.search = armory_clean_search(search) or None
        self.pages = pages  # Each element is a list of items for that page
        self.embeds = embeds
        self.catalog = catalog
        self.itemtype = itemtype
        self.armor_slot = armor_slot
        self.embed_title = (
            _("{user}'s armor").format(user=ctx.disp) if catalog == "armor" else None
        )
        self.lowest = lowest
        self.highest = highest
        self.gear_filters = {f"slot:{armor_slot}"} if catalog == "armor" and armor_slot else set()
        self.armor_source = [item for page in pages for item in page] if catalog == "armor" else []
        self.cached_pages = {catalog: pages}
        self.cached_embeds = {catalog: embeds}
        self.current_page = 0
        self.selected_item_id = (
            pages[0][0].get("armory_key") or f"weapon:{pages[0][0]['id']}"
        ) if pages and pages[0] else None
        self.sort_mode = "strength"
        self.message = None
        if catalog == "armor" and self.gear_filters:
            self.rebuild_armor_pages()
        if not getattr(ctx.bot, "equipment_combat_enabled", False):
            self.remove_item(self.gear_tab)
        else:
            self._style_gear_button()
        self.sync_dynamic_components()

    def selected_item(self):
        for item in self._current_items():
            key = item.get("armory_key") or f"weapon:{item['id']}"
            if key == self.selected_item_id:
                return item
        return None

    def _current_items(self):
        if not self.pages or self.current_page >= len(self.pages):
            return []
        return self.pages[self.current_page] or []

    def sync_dynamic_components(self):
        for child in list(self.children):
            if isinstance(
                child,
                (ArmoryItemSelect, ArmoryActionSelect, ArmorySortSelect, ArmoryGearFilterSelect),
            ):
                self.remove_item(child)
        if self.catalog == "armor":
            self.add_item(ArmoryGearFilterSelect(self))
            if self.pages and self.pages[self.current_page]:
                if self.selected_item() is None:
                    first = self.pages[self.current_page][0]
                    self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
                self.add_item(ArmoryItemSelect(self))
                self.add_item(ArmoryActionSelect(self))
            return
        if self.pages and self.pages[self.current_page]:
            if self.selected_item() is None:
                first = self.pages[self.current_page][0]
                self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
            self.add_item(ArmoryItemSelect(self))
            self.add_item(ArmoryActionSelect(self))
            self.add_item(ArmorySortSelect(self))

    def apply_sort(self, mode):
        items = [item for page in self.pages for item in page]
        self.sort_mode = mode
        if mode == "value":
            items.sort(key=lambda item: (-int(item.get("value", 0) or 0), -int(item["id"])))
        elif mode == "name":
            items.sort(key=lambda item: (str(item.get("name", "")).lower(), -int(item["id"])))
        elif mode == "newest":
            items.sort(key=lambda item: -int(item["id"]))
        else:
            items.sort(key=lambda item: (
                -float(item.get("sort_stat", (item.get("damage", 0) or 0) + (item.get("armor", 0) or 0)) or 0),
                -int(item["id"]),
            ))
        items = armory_sort_equipped_first(items, catalog=self.catalog, filters=self.gear_filters)
        self.pages = list(chunks(items, 5))
        self.embeds = [
            self.cog.invembed(
                self.ctx, page, index, len(self.pages) - 1, title=self.embed_title,
                search=self.search if self.catalog == "weapons" else None,
            )
            for index, page in enumerate(self.pages)
        ]
        self.current_page = 0
        first = self.pages[0][0] if self.pages and self.pages[0] else None
        self.selected_item_id = (first.get("armory_key") or f"weapon:{first['id']}") if first else None
        if self.catalog == "armor":
            self._stamp_armor_filter_footer()

    def rebuild_armor_pages(self) -> None:
        title = self.embed_title or _("{user}'s armor").format(user=self.ctx.disp)
        self.embed_title = title
        rows = [
            item
            for item in self.armor_source
            if armory_item_matches_gear_filters(item, self.gear_filters)
        ]
        if not rows:
            empty = discord.Embed(
                title=title,
                description="No armor matches these filters. Clear the filter menu to see everything.",
                colour=discord.Colour.blurple(),
            )
            empty.set_footer(text=armory_gear_filter_labels(self.gear_filters))
            self.pages = []
            self.embeds = [empty]
            self.current_page = 0
            self.selected_item_id = None
            return
        previous_key = self.selected_item_id
        self.pages = list(chunks(rows, 5))
        self.apply_sort(self.sort_mode)
        if previous_key and armory_item_still_listed(self.pages, previous_key):
            self.selected_item_id = previous_key
            for index, page in enumerate(self.pages):
                for item in page:
                    key = item.get("armory_key") or f"weapon:{item['id']}"
                    if key == previous_key:
                        self.current_page = index
                        return

    def _stamp_armor_filter_footer(self) -> None:
        label = armory_gear_filter_labels(self.gear_filters)
        for embed in self.embeds:
            page = embed.footer.text if embed.footer and embed.footer.text else ""
            if page and " · " not in page:
                embed.set_footer(text=f"{page} · {label}")
            elif not page:
                embed.set_footer(text=label)

    async def handle_armor_action(self, interaction, item, action):
        if not await _require_armory_owner(self.ctx, interaction):
            return
        from classes.equipment.repository import equip_item, unequip_item

        item_id = int(item["id"])
        if action == "compare":
            async with self.ctx.bot.pool.acquire() as conn:
                equipped = await conn.fetchrow(
                    """
                    SELECT i.*
                      FROM equipment_loadout l
                      JOIN equipment_items i ON i.id = l.equipment_id
                     WHERE l.user_id = $1
                       AND l.slot = $3
                       AND i.owner_id = l.user_id
                       AND i.id <> $2
                    """,
                    self.ctx.author.id,
                    item_id,
                    item.get("slot") or "chest",
                )
            embed = discord.Embed(title=f"Compare: {item['name']}", color=discord.Color.blurple())
            embed.add_field(name="Selected", value=self.cog._armor_stat_block(item), inline=False)
            if equipped:
                from classes.equipment.definitions import MODIFIERS

                modifier_rows = await self.ctx.bot.pool.fetch(
                    """
                    SELECT modifier_id
                      FROM equipment_modifiers
                     WHERE equipment_id = $1
                     ORDER BY id
                    """,
                    int(equipped["id"]),
                )
                equipped_row = self.cog._armory_armor_row(dict(equipped))
                labels = [
                    MODIFIERS[row["modifier_id"]]["name"]
                    if row["modifier_id"] in MODIFIERS
                    else str(row["modifier_id"]).replace("_", " ").title()
                    for row in modifier_rows
                ]
                equipped_row["enchantments"] = ", ".join(labels) if labels else "None"
                embed.add_field(
                    name=f"Equipped: {equipped['name']}",
                    value=self.cog._armor_stat_block(equipped_row),
                    inline=False,
                )
            else:
                embed.add_field(name="Equipped", value="Nothing is worn in that slot.", inline=False)
            return await interaction.response.send_message(embed=embed, ephemeral=True)

        if action in {"armor_lock", "armor_unlock"}:
            if not self._equipment_open():
                return await interaction.response.send_message(
                    armory_salvage_result("closed", None), ephemeral=True
                )
            from classes.equipment.protection import lock_result_text
            from classes.equipment.repository import set_piece_lock

            await interaction.response.defer()
            async with self.ctx.bot.pool.acquire() as conn:
                status, result = await set_piece_lock(
                    conn, self.ctx.author.id, item_id, action == "armor_lock"
                )
            await self.refresh_from_db()
            await self.redraw_message()
            return await interaction.followup.send(
                lock_result_text(status, result, item_id, self.ctx.clean_prefix), ephemeral=True
            )

        if action == "salvage":
            if not self._equipment_open():
                return await interaction.response.send_message(
                    armory_salvage_result("closed", None), ephemeral=True
                )
            blocker = armory_salvage_blocker(item)
            if blocker:
                return await interaction.response.send_message(
                    armory_salvage_result(blocker, None), ephemeral=True
                )
            from classes.equipment.economy import salvage_yield

            preview = salvage_yield(
                str(item.get("rarity") or "common").lower(),
                str(item.get("archetype") or "").lower(),
                int(item.get("value") or 0),
            )
            confirm = ArmorySalvageConfirmView(self, item_id)
            return await interaction.response.send_message(
                armory_salvage_prompt(item, _armory_material_text(preview)),
                view=confirm,
                ephemeral=True,
            )

        await interaction.response.defer()
        async with self.ctx.bot.pool.acquire() as conn:
            if action == "equip":
                status, worn = await equip_item(conn, self.ctx.author.id, item_id)
                if status == "missing":
                    message = "You do not own that piece of armor."
                elif status == "already":
                    message = "That piece is already worn."
                elif status == "closed":
                    message = "That armor slot is not open yet."
                elif status == "listed":
                    message = "That piece is listed in the gear shop. Take it down before wearing it."
                else:
                    message = f"You wear **{worn['name']}**. Equipping does not bind it."
            else:
                status, removed = await unequip_item(conn, self.ctx.author.id, item_id)
                message = "Nothing came off." if status == "missing" else f"You put away piece `{removed}`."
        await self.refresh_from_db()
        await self.redraw_message()
        await interaction.followup.send(message)

    def _equipment_open(self) -> bool:
        cog = self.ctx.bot.get_cog("Equipment")
        return bool(cog and getattr(cog, "available", False))

    async def salvage_armor(self, item_id: int) -> str:
        """Destroy one owned armor piece for materials, then refresh this menu."""
        from classes.equipment.repository import salvage_piece

        if not self._equipment_open():
            return armory_salvage_result("closed", None)
        async with self.ctx.bot.pool.acquire() as conn:
            status, result = await salvage_piece(conn, self.ctx.author.id, item_id)
        if status == "salvaged" and result:
            result = {**result, "materials_text": _armory_material_text(result["materials"])}
        try:
            await self.refresh_from_db()
            await self.redraw_message()
        except Exception:
            _log.exception("Armory refresh after salvage failed for piece %s", item_id)
        return armory_salvage_result(status, result)

    def _is_allowed_user(self, user_id: int) -> bool:
        return int(user_id) in _armory_owner_ids(self.ctx)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _require_armory_owner(self.ctx, interaction)

    async def invoke_command(self, command, *args, **kwargs):
        previous = self.ctx.command
        self.ctx.command = command
        try:
            try:
                allowed = await command.can_run(self.ctx)
            except commands.CommandOnCooldown as exc:
                return False, f"That action is ready again in {max(1, int(exc.retry_after))} second(s)."
            except commands.CheckFailure as exc:
                return False, str(exc).strip() or "You cannot use that action right now."
            if not allowed:
                return False, "You cannot use that action right now."
            result = await command.callback(command.cog, self.ctx, *args, **kwargs)
            if not invoke_callback_succeeded(result):
                return False, "Action did not complete."
            return True, "Action completed in this channel."
        except (discord.HTTPException, discord.Forbidden) as exc:
            _log.exception("Armory action Discord error for %s", getattr(command, "name", command))
            return False, f"Action failed: {exc}"
        except Exception as exc:
            _log.exception("Armory action failed for %s", getattr(command, "name", command))
            return False, f"Action failed: {exc}"
        finally:
            self.ctx.command = previous

    async def refresh_from_db(self) -> None:
        """Drop stale page caches and reload the open catalog from the database."""
        self.cached_pages.clear()
        self.cached_embeds.clear()
        if self.catalog == "armor":
            rows = await self.cog._fetch_armory_armor(
                self.ctx.author.id, self.lowest, self.highest
            )
            self.armor_source = rows
            title = self.embed_title or _("{user}'s armor").format(user=self.ctx.disp)
            self.embed_title = title
            self.rebuild_armor_pages()
            return
        else:
            rows = await self.cog._fetch_armory_weapons(
                self.ctx.author.id, self.itemtype or "All", self.lowest, self.highest
            )
            rows = [row for row in rows if armory_name_matches(row, self.search)]
            title = None
        self.embed_title = title
        if not rows:
            self.pages = []
            self.embeds = [
                discord.Embed(
                    title=title or _("{user}'s inventory includes").format(user=self.ctx.disp),
                    description=(
                        f"No weapons match `{self.search}`. Use Filters to change or clear the search."
                        if self.search
                        else "Nothing in this range right now. Use Filters or Gear to look elsewhere."
                    ),
                    colour=discord.Colour.blurple(),
                )
            ]
            self.current_page = 0
            self.selected_item_id = None
            return
        previous_key = self.selected_item_id
        self.pages = list(chunks(rows, 5))
        self.apply_sort(self.sort_mode)
        if previous_key and armory_item_still_listed(self.pages, previous_key):
            self.selected_item_id = previous_key
            for index, page in enumerate(self.pages):
                for item in page:
                    key = item.get("armory_key") or f"weapon:{item['id']}"
                    if key == previous_key:
                        self.current_page = index
                        return

    async def redraw_message(self) -> None:
        if self.message is None:
            return
        if not self.embeds:
            return
        self.sync_dynamic_components()
        try:
            await self.message.edit(embed=self.embeds[self.current_page], view=self)
        except discord.HTTPException:
            _log.exception("Could not refresh the armory message")

    async def start(self):
        """Send the initial embed and attach this view to it."""
        self.message = await self.ctx.send(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(label="First", style=discord.ButtonStyle.blurple)
    async def go_first(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Jump to the first page."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        if not self.embeds:
            return await interaction.response.send_message("This list is empty.", ephemeral=True)
        self.current_page = 0
        if self._current_items():
            first = self.pages[0][0]
            self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
        self.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.embeds[self.current_page], view=self
        )

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.blurple)
    async def go_previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Go back one page."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        if self.current_page > 0:
            self.current_page -= 1
            items = self._current_items()
            if items:
                first = items[0]
                self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
            self.sync_dynamic_components()
            await interaction.response.edit_message(
                embed=self.embeds[self.current_page], view=self
            )
        else:
            # Optionally tell the user they're on the first page
            await interaction.response.send_message(
                "Already on the first page.", ephemeral=True
            )

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def stop_pages(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Stop the paginator (removes all buttons)."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        await interaction.response.defer()  # Acknowledge the button press
        await interaction.delete_original_response()
        self.stop()  # Stop listening to button presses

    @discord.ui.button(label="Next", style=discord.ButtonStyle.blurple)
    async def go_next(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Advance forward one page."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        if self.current_page < len(self.embeds) - 1:
            self.current_page += 1
            items = self._current_items()
            if items:
                first = items[0]
                self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
            self.sync_dynamic_components()
            await interaction.response.edit_message(
                embed=self.embeds[self.current_page], view=self
            )
        else:
            await interaction.response.send_message(
                "Already on the last page.", ephemeral=True
            )

    @discord.ui.button(label="Last", style=discord.ButtonStyle.blurple)
    async def go_last(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Jump to the last page."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        if not self.embeds:
            return await interaction.response.send_message("This list is empty.", ephemeral=True)
        self.current_page = len(self.embeds) - 1
        items = self._current_items()
        if items:
            first = items[0]
            self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
        self.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.embeds[self.current_page], view=self
        )

    @discord.ui.button(label="Copy IDs", style=discord.ButtonStyle.green)
    async def copy_ids(self, interaction: discord.Interaction, button: discord.ui.Button):
        """
        Collect the item IDs from the current page and send them to the channel.
        """
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        current_items = self._current_items()
        if not current_items:
            return await interaction.response.send_message("Nothing on this page.", ephemeral=True)
        item_ids = [
            f"armor {item['id']}" if item.get("armory_kind") == "armor" else str(item["id"])
            for item in current_items
        ]
        joined_ids = ", ".join(item_ids)

        await interaction.response.send_message(joined_ids, ephemeral=True)

    @discord.ui.button(label="Filters", style=discord.ButtonStyle.secondary, row=1)
    async def filters_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_armory_owner(self.ctx, interaction):
            return
        if self.catalog == "armor":
            return await self.open_salvage_all(interaction)
        await interaction.response.send_modal(ArmoryFilterModal(self))

    async def open_salvage_all(self, interaction: discord.Interaction):
        """Gear tab: confirm, then salvage every unprotected piece the current filter shows."""
        if not self._equipment_open():
            return await interaction.response.send_message(
                armory_salvage_result("closed", None), ephemeral=True
            )
        from classes.equipment.protection import (
            mass_salvage_confirm_text,
            mass_salvage_nothing_text,
            plan_mass_salvage,
        )

        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.cog._fetch_salvage_candidates(self.ctx.author.id)
        shown = {int(item["id"]) for item in self.armor_source if armory_item_matches_gear_filters(item, self.gear_filters)}
        plan = plan_mass_salvage([row for row in rows if int(row["id"]) in shown])
        if not plan["ids"]:
            return await interaction.followup.send(
                mass_salvage_nothing_text(plan["skipped"], self.ctx.clean_prefix), ephemeral=True
            )
        text = mass_salvage_confirm_text(plan, _armory_material_text(plan["materials"]))
        scope = armory_gear_filter_labels(self.gear_filters)
        await interaction.followup.send(
            f"Scope: **{scope}**\n{text}",
            view=ArmorySalvageAllConfirmView(self, plan["ids"]),
            ephemeral=True,
        )

    async def salvage_all_armor(self, ids) -> str:
        from classes.equipment.protection import mass_salvage_result_text
        from classes.equipment.repository import salvage_many

        if not self._equipment_open():
            return armory_salvage_result("closed", None)
        async with self.ctx.bot.pool.acquire() as conn:
            summary = await salvage_many(conn, self.ctx.author.id, ids)
        try:
            await self.refresh_from_db()
            await self.redraw_message()
        except Exception:
            _log.exception("Armory refresh after Salvage All failed")
        return mass_salvage_result_text(summary, _armory_material_text(summary["materials"]))

    @discord.ui.button(label="Inventory", style=discord.ButtonStyle.secondary, row=1)
    async def inventory_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_armory_owner(self.ctx, interaction):
            return
        await interaction.response.defer()
        await self.ctx.invoke(self.ctx.bot.get_command("inventory"))

    @discord.ui.button(label="Loadouts", style=discord.ButtonStyle.secondary, row=1)
    async def loadouts_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await _require_armory_owner(self.ctx, interaction):
            return
        await interaction.response.defer()
        await self.ctx.invoke(self.ctx.bot.get_command("preset"))

    @discord.ui.button(label="Gear", style=discord.ButtonStyle.secondary, row=1)
    async def gear_tab(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Switch the armory embed between weapons and armor."""
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message(ARMORY_OWNER_ONLY, ephemeral=True)
            return
        target = "weapons" if self.catalog == "armor" else "armor"
        if target == "armor":
            if not self.armor_source:
                rows = await self.cog._fetch_armory_armor(
                    self.ctx.author.id, self.lowest, self.highest
                )
                if not rows:
                    return await interaction.response.send_message(
                        "You do not have any armor yet.", ephemeral=True
                    )
                self.armor_source = rows
            self.catalog = "armor"
            self.embed_title = _("{user}'s armor").format(user=self.ctx.disp)
            self.rebuild_armor_pages()
            self._style_gear_button()
            self.sync_dynamic_components()
            return await interaction.response.edit_message(
                embed=self.embeds[self.current_page], view=self
            )
        if target not in self.cached_pages:
            rows = await self.cog._fetch_armory_weapons(
                self.ctx.author.id, "All", self.lowest, self.highest
            )
            rows = [row for row in rows if armory_name_matches(row, self.search)]
            if not rows:
                return await interaction.response.send_message(
                    f"No weapons match `{self.search}`." if self.search else "Your weapon inventory is empty.",
                    ephemeral=True,
                )
            title = None
            self.embed_title = title
            pages = list(chunks(rows, 5))
            embeds = [
                self.cog.invembed(self.ctx, page, index, len(pages) - 1, title=title, search=self.search)
                for index, page in enumerate(pages)
            ]
            self.cached_pages[target] = pages
            self.cached_embeds[target] = embeds
        self.catalog = target
        self.embed_title = None
        self.pages = self.cached_pages[target]
        self.embeds = self.cached_embeds[target]
        self.current_page = 0
        first = self.pages[0][0]
        self.selected_item_id = first.get("armory_key") or f"weapon:{first['id']}"
        self._style_gear_button()
        self.sync_dynamic_components()
        await interaction.response.edit_message(
            embed=self.embeds[self.current_page], view=self
        )

    def _style_gear_button(self):
        if self.catalog == "armor":
            self.gear_tab.label = "Weapons"
            self.gear_tab.style = discord.ButtonStyle.blurple
            self.filters_button.label = "Salvage All"
            self.filters_button.style = discord.ButtonStyle.danger
            self.filters_button.emoji = "🔨"
        else:
            self.gear_tab.label = "Gear"
            self.gear_tab.style = discord.ButtonStyle.secondary
            self.filters_button.label = "Filters"
            self.filters_button.style = discord.ButtonStyle.secondary
            self.filters_button.emoji = None


INVENTORY_HOME = "__home__"
INVENTORY_PAGE = 25

# The inventory's pictures (custom emotes, inventory set uploaded 2026-10-26).
INVENTORY_EMOJI = {
    "category:home": "<:inv_satchel:1564058722081443991>",
    "category:amulets": "<:inv_amulets:1564058490346147860>",
    "category:potions": "<:inv_potions:1564058567214895144>",
    "category:elixirs": "<:inv_elixirs:1564058496318574715>",
    "category:key_items": "<:inv_key_items:1564058500781449336>",
    "category:divine_shards": "<:inv_shards:1564058724367335595>",
    "button:drink": "<:inv_drink:1564058493906853938>",
    "button:use": "<:inv_use:1564058712845451395>",
    "button:equip": "<:inv_equip:1564058498655068191>",
    "button:recycle": "<:inv_recycle:1564058718008639508>",
    "button:refresh": "<:inv_refresh:1564058720143540295>",
    "potion:ascension": "<:inv_ascension_potion:1564058492107628676>",
    "potion:candy": "<:inv_level_candy:1564058503272734780>",
    "potion:highcandy": "<:inv_super_level_candy:1564058729639313428>",
    "potion:pet_mind_wipe": "<:inv_pet_mind_wipe:1564058487934288032>",
    "potion:pet_element_scroll": "<:inv_pet_element_scroll:1564058519127335134>",
    "potion:weapon_element_scroll": "<:inv_weapon_element_scroll:1564058716079394906>",
    "potion:splice_final_potion": "<:inv_splice_final_potion:1564058727013687446>",
    "potion:theme_trade_contract": "<:inv_theme_contract:1564058710244990976>",
    "amulet:health": "<:healthamulet:1473320566005170470>",
    "amulet:attack": "<:attackamulet:1473320623202893895>",
    "amulet:defense": "<:defenseamulet:1473320597047087134>",
    "amulet:balanced": "<:balancedamulet:1473320652009111702>",
    "potion:reset": "<:Resetpotion2:1245040954382090270>",
    "potion:pet_age_potion": "<:ageup:1473265287238385797>",
    "potion:pet_speed_growth_potion": "<:finalpotion:1473265347581710346>",
    "potion:pet_xp_potion": "<:SplicePotion:1473266873612107836>",
    "shard:Good": "<:GoodShard:1472140691667816479>",
    "shard:Evil": "<:EvilShard:1472140682759110716>",
    "shard:Chaos": "<:ChaosShard:1472140674215444521>",
}


def _inventory_emoji(text):
    """A select option's emoji from "<:name:id>" or a plain emoji (None when there's none)."""
    if not text:
        return None
    try:
        return discord.PartialEmoji.from_str(str(text))
    except Exception:
        return None


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


class InventoryCategorySelect(discord.ui.Select):
    """Row 0: the overview, then each category with how much is in it."""

    def __init__(self, inventory_view: "InventoryCategoryView"):
        self.inventory_view = inventory_view
        options = [
            discord.SelectOption(
                label="Overview",
                value=INVENTORY_HOME,
                description="Everything at a glance",
                emoji=_inventory_emoji(INVENTORY_EMOJI["category:home"]),
                default=inventory_view.selected_key == INVENTORY_HOME,
            )
        ]
        for category in inventory_view.categories[:24]:
            options.append(
                discord.SelectOption(
                    label=category["label"][:100],
                    value=category["key"],
                    description=str(category.get("overview") or category["description"])[:100],
                    emoji=_inventory_emoji(category.get("emoji")),
                    default=category["key"] == inventory_view.selected_key,
                )
            )
        super().__init__(placeholder="Choose a category", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        view = self.inventory_view
        if not view._is_allowed_user(interaction.user.id):
            return await interaction.response.send_message("This inventory isn't yours.", ephemeral=True)
        view.selected_key = self.values[0]
        view.detail_mode = False
        view.selected_entry_key = None
        view.item_page = 0
        view.confirm = None
        view.sync_controls()
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class InventoryEntrySelect(discord.ui.Select):
    """Row 1: the items on this page of the category, to open one up."""

    def __init__(self, inventory_view: "InventoryCategoryView"):
        self.inventory_view = inventory_view
        category = inventory_view.selected_category()
        entries = inventory_view.visible_entries()
        options = [
            discord.SelectOption(
                label=entry["select_label"][:100],
                value=entry["entry_key"],
                description=str(entry.get("select_description") or "")[:100] or None,
                emoji=_inventory_emoji(entry.get("emoji") or (category or {}).get("emoji")),
                default=entry["entry_key"] == inventory_view.selected_entry_key,
            )
            for entry in entries[:INVENTORY_PAGE]
        ]
        super().__init__(
            placeholder="Open an item",
            min_values=1,
            max_values=1,
            options=options or [discord.SelectOption(label="Nothing here", value="__none__", default=True)],
            row=1,
            disabled=not entries,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.inventory_view
        if not view._is_allowed_user(interaction.user.id):
            return await interaction.response.send_message("This inventory isn't yours.", ephemeral=True)
        if self.values[0] == "__none__":
            return await interaction.response.defer()
        view.selected_entry_key = self.values[0]
        view.detail_mode = True
        view.confirm = None
        view.sync_controls()
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

class InventoryTargetConsumeModal(discord.ui.Modal):
    def __init__(self, inventory_view: "InventoryCategoryView", entry: dict):
        super().__init__(title=f"Use {entry['name']}"[:45])
        self.inventory_view = inventory_view
        self.entry = entry
        target_kind = "weapon" if entry["consume_key"] == "weapelement" else "pet"
        self.target_input = discord.ui.TextInput(
            label=f"{target_kind.title()} ID",
            placeholder=f"Enter the {target_kind} ID",
            max_length=20,
        )
        self.add_item(self.target_input)
        self.element_input = None
        if entry["consume_key"] in {"petelement", "weapelement"}:
            self.element_input = discord.ui.TextInput(
                label="New element",
                placeholder="Example: fire",
                max_length=30,
            )
            self.add_item(self.element_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not self.inventory_view._is_allowed_user(interaction.user.id):
            return await interaction.response.send_message("This inventory isn't yours.", ephemeral=True)
        target = str(self.target_input.value).strip()
        if not target.isdigit():
            return await interaction.response.send_message("The target ID must be a number.", ephemeral=True)
        extra = str(self.element_input.value).strip() if self.element_input else None
        await interaction.response.defer(ephemeral=True)
        ok, message = await self.inventory_view.cog._invoke_consume_from_inventory(
            self.inventory_view.ctx,
            str(self.entry["consume_key"]),
            target,
            extra,
        )
        await self.inventory_view.reload_categories()
        self.inventory_view._restore_selected_entry(self.entry["entry_key"])
        self.inventory_view.sync_controls()
        if interaction.message:
            await interaction.message.edit(
                embed=self.inventory_view.build_embed(),
                view=self.inventory_view,
            )
        if message:
            await interaction.followup.send(message, ephemeral=True)


class InventoryCategoryView(discord.ui.View):
    """$inventory: an overview, a page per category, and each item up close with the actions that fit it
    (equip and recycle amulets, use potions, drink elixirs). Recycling and drinking ask first."""

    def __init__(self, ctx: commands.Context, cog: "Profile", categories: list[dict], timeout: float = 180.0):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.cog = cog
        self.categories = categories
        self.selected_key = INVENTORY_HOME
        self.selected_entry_key: str | None = None
        self.detail_mode = False
        self.item_page = 0
        self.confirm: dict | None = None      # {"action": "drink" | "recycle", "entry_key": ...} while asking
        self.message = None
        self.sync_controls()

    def _is_allowed_user(self, user_id: int) -> bool:
        allowed_user_ids = {int(self.ctx.author.id)}
        alt_invoker_id = getattr(self.ctx, "alt_invoker_id", None)
        if alt_invoker_id is not None:
            allowed_user_ids.add(int(alt_invoker_id))
        return int(user_id) in allowed_user_ids

    # ---- what's selected -------------------------------------------------------------------------

    def selected_category(self) -> dict | None:
        if self.selected_key == INVENTORY_HOME:
            return None
        for category in self.categories:
            if category["key"] == self.selected_key:
                return category
        return None

    def visible_entries(self) -> list[dict]:
        category = self.selected_category()
        if not category:
            return []
        start = self.item_page * INVENTORY_PAGE
        return list(category.get("entries", []))[start:start + INVENTORY_PAGE]

    def selected_entry(self) -> dict | None:
        category = self.selected_category()
        if not category:
            return None
        for entry in category.get("entries", []):
            if entry["entry_key"] == self.selected_entry_key:
                return entry
        return None

    def working_elixirs(self) -> list[dict]:
        for category in self.categories:
            if category["key"] == "elixirs":
                return list(category.get("working", []))
        return []

    def drink_problem(self, entry: dict) -> str | None:
        """Why an elixir can't be drunk right now (None when it can)."""
        working = self.working_elixirs()
        same = next((w for w in working if w["elixir"] == entry["elixir_id"]), None)
        if same:
            return f"{elixirs.label(same['elixir'], same['quality'], with_emoji=False)} is already working (ends <t:{int(same['expires_at'].timestamp())}:R>)."
        if len(working) >= elixirs.ACTIVE_MAX:
            return f"{elixirs.ACTIVE_MAX} elixirs are already working. Wait for one to wear off."
        if int(entry.get("quantity") or 0) < 1:
            return "You don't have any left."
        return None

    # ---- buttons ------------------------------------------------------------------------------

    def _button(self, label, style, callback, row, *, disabled=False, emoji=None):
        button = discord.ui.Button(label=label, style=style, row=row, disabled=disabled, emoji=emoji)
        button.callback = callback
        self.add_item(button)

    def sync_controls(self):
        self.clear_items()
        self.add_item(InventoryCategorySelect(self))
        category = self.selected_category()
        entries = category.get("entries", []) if category else []
        entry = self.selected_entry() if self.detail_mode else None

        if self.confirm and entry:
            # Asking first: only the answer buttons.
            if self.confirm["action"] == "drink":
                self._button("Drink it", discord.ButtonStyle.success, self.confirm_action, 1, emoji=_inventory_emoji(INVENTORY_EMOJI["button:drink"]))
            else:
                self._button("Recycle it", discord.ButtonStyle.danger, self.confirm_action, 1, emoji=_inventory_emoji(INVENTORY_EMOJI["button:recycle"]))
            self._button("Cancel", discord.ButtonStyle.secondary, self.cancel_action, 1)
            return

        if entries:
            self.add_item(InventoryEntrySelect(self))
        if len(entries) > INVENTORY_PAGE:
            self._button("◀ Items", discord.ButtonStyle.secondary, self.prev_item_page, 2, disabled=self.item_page == 0)
            self._button("Items ▶", discord.ButtonStyle.secondary, self.next_item_page, 2,
                         disabled=(self.item_page + 1) * INVENTORY_PAGE >= len(entries))

        if entry:
            kind = entry["kind"]
            if kind == "amulet":
                if entry.get("equipped"):
                    self._button("Unequip", discord.ButtonStyle.secondary, self.unequip_selected_amulet, 3)
                else:
                    self._button("Equip", discord.ButtonStyle.success, self.equip_selected_amulet, 3, emoji=_inventory_emoji(INVENTORY_EMOJI["button:equip"]))
                self._button("Recycle", discord.ButtonStyle.danger, self.ask_recycle, 3,
                             disabled=not entry.get("recycle_enabled"), emoji=_inventory_emoji(INVENTORY_EMOJI["button:recycle"]))
            elif kind == "potion":
                self._button("Use", discord.ButtonStyle.success, self.consume_selected_potion, 3,
                             disabled=not entry.get("button_enabled"), emoji=_inventory_emoji(INVENTORY_EMOJI["button:use"]))
            elif kind == "elixir":
                self._button("Drink", discord.ButtonStyle.success, self.ask_drink, 3,
                             disabled=self.drink_problem(entry) is not None, emoji=_inventory_emoji(INVENTORY_EMOJI["button:drink"]))
            self._button("Back", discord.ButtonStyle.secondary, self.back_to_list, 3)

        self._button("Refresh", discord.ButtonStyle.secondary, self.refresh_inventory, 4, emoji=_inventory_emoji(INVENTORY_EMOJI["button:refresh"]))
        self._button("Armory", discord.ButtonStyle.primary, self.open_armory, 4)
        self._button("Loadouts", discord.ButtonStyle.primary, self.open_loadouts, 4)
        self._button("Close", discord.ButtonStyle.danger, self.close_inventory, 4)

    # ---- pages ----------------------------------------------------------------------------------

    def build_embed(self) -> discord.Embed:
        category = self.selected_category()
        if category is None:
            return self.build_home_embed()
        entry = self.selected_entry() if self.detail_mode else None
        if entry is not None:
            if self.confirm:
                return self.build_confirm_embed(entry)
            return self.build_detail_embed(category, entry)
        return self.build_list_embed(category)

    def _base(self, title: str, colour: discord.Colour, description: str | None = None) -> discord.Embed:
        embed = discord.Embed(title=title, colour=colour, description=description)
        embed.set_author(name=f"{self.ctx.author.display_name}'s inventory", icon_url=self.ctx.author.display_avatar.url)
        return embed

    def _working_lines(self) -> list[str]:
        return [
            f"{elixirs.label(w['elixir'], w['quality'])}: {elixirs.effect_text(w['elixir'], w['quality'])} · ends <t:{int(w['expires_at'].timestamp())}:R>"
            for w in self.working_elixirs()
        ]

    def build_home_embed(self) -> discord.Embed:
        embed = self._base("Inventory", discord.Colour.blurple(),
                           f"{INVENTORY_EMOJI['category:home']} Pick a category below. Weapons and armour are in `$armory`.")
        if not self.categories:
            embed.add_field(name="Empty", value="Nothing in your bags yet.", inline=False)
            return embed
        embed.add_field(
            name="Your bags",
            value="\n".join(f"{c.get('emoji', '📦')} **{c['label']}** · {c.get('overview') or c['description']}" for c in self.categories),
            inline=False,
        )
        working = self._working_lines()
        if working:
            embed.add_field(name=f"⚗️ Working now ({len(working)} of {elixirs.ACTIVE_MAX})", value="\n".join(working), inline=False)
        return embed

    def build_list_embed(self, category: dict) -> discord.Embed:
        embed = self._base(category["label"], discord.Colour.blurple(), f"{category.get('emoji', '📦')} {category['description']}")
        if category["key"] == "elixirs":
            working = self._working_lines()
            embed.add_field(
                name=f"Working now ({len(working)} of {elixirs.ACTIVE_MAX})",
                value="\n".join(working) if working else "Nothing yet. Open an elixir below to drink it.",
                inline=False,
            )
        chunks = category.get("summary_chunks", [])
        if not chunks:
            embed.add_field(name="​", value="Nothing in here.", inline=False)
        for chunk in chunks[:5]:
            embed.add_field(name="​", value=chunk, inline=False)
        entries = category.get("entries", [])
        if entries:
            pages = max(1, math.ceil(len(entries) / INVENTORY_PAGE))
            embed.set_footer(text=f"Open an item below to see it up close" + (f" · page {self.item_page + 1}/{pages}" if pages > 1 else ""))
        return embed

    def build_detail_embed(self, category: dict, entry: dict) -> discord.Embed:
        kind = entry["kind"]
        if kind == "amulet":
            status = "🟢 Equipped" if entry.get("equipped") else "Stored"
            embed = self._base(entry["name"], discord.Colour.gold(), f"{status} · ID `{entry['amulet_id']}`")
            embed.add_field(name="Stats", value=(
                f"❤️ HP +{int(entry['hp']):,}\n⚔️ ATK +{int(entry['attack']):,}\n🛡️ DEF +{int(entry['defense']):,}"), inline=True)
            embed.add_field(name="Details", value=(
                f"Tier **{entry['tier']}** · {str(entry['amulet_type']).title()}\nValue **${int(entry['value']):,}**"), inline=True)
            embed.add_field(name="Recycling gives", value=entry.get("refund_preview") or "Can't be recycled right now.", inline=False)
            embed.set_footer(text="Recycling has a 3 minute cooldown.")
            return embed

        if kind == "potion":
            embed = self._base(entry["name"], discord.Colour.purple(), entry["description"])
            embed.add_field(name="You have", value=f"×{int(entry['quantity']):,}", inline=True)
            embed.add_field(name="Command", value=f"`$consume {entry['usage_command']}`", inline=True)
            embed.add_field(name="Using it", value=entry.get("action_text") or "Press Use.", inline=False)
            if entry.get("button_note"):
                embed.add_field(name="Note", value=entry["button_note"], inline=False)
            return embed

        if kind == "elixir":
            elixir_id, quality = entry["elixir_id"], entry["quality"]
            embed = self._base(entry["name"], discord.Colour.green(),
                               f"{elixirs.emoji(elixir_id)} **{elixirs.effect_text(elixir_id, quality)}**")
            embed.add_field(name="You have", value=f"×{int(entry['quantity'])} of {elixirs.STACK}", inline=True)
            embed.add_field(name="Lasts", value=f"{elixirs.ACTIVE_MINUTES // 60} hours, every battle", inline=True)
            embed.add_field(name="Strength", value=" · ".join(
                f"{'**' if q == quality else ''}{elixirs.QUALITY_NAMES[q]} {elixirs._num(elixirs.ELIXIRS[elixir_id]['values'][q])}%{'**' if q == quality else ''}"
                for q in range(3)), inline=False)
            problem = self.drink_problem(entry)
            embed.add_field(name="Status", value=problem or "Ready to drink.", inline=False)
            embed.set_footer(text="Trade with $trade add elixir · sell on $elixir market")
            return embed

        if kind == "key_item":
            embed = self._base(entry["name"], discord.Colour.dark_teal(), entry["description"])
            embed.add_field(name="Quantity", value=f"×{int(entry['quantity'])}", inline=True)
            embed.add_field(name="Quest", value=entry.get("quest_name") or "Unknown", inline=True)
            embed.set_footer(text="Quest items can't be traded, sold or used outside their quest.")
            return embed

        return self._base(entry.get("name", category["label"]), discord.Colour.blurple(), entry.get("description", ""))

    def build_confirm_embed(self, entry: dict) -> discord.Embed:
        if self.confirm["action"] == "drink":
            elixir_id, quality = entry["elixir_id"], entry["quality"]
            working = self.working_elixirs()
            embed = self._base(f"Drink {entry['name']}?", discord.Colour.green(), (
                f"{elixirs.emoji(elixir_id)} **{elixirs.effect_text(elixir_id, quality)}**\n"
                f"It works in every battle, PvE and PvP, for **{elixirs.ACTIVE_MINUTES // 60} hours** from now "
                f"(until <t:{int(discord.utils.utcnow().timestamp()) + elixirs.ACTIVE_MINUTES * 60}:t>)."))
            embed.add_field(
                name=f"After this: {len(working) + 1} of {elixirs.ACTIVE_MAX} working",
                value="\n".join(self._working_lines()) or "This will be your only one.",
                inline=False,
            )
            embed.set_footer(text="Once it's drunk it can't be undone.")
            return embed
        embed = self._base(f"Recycle {entry['name']}?", discord.Colour.red(), "The amulet is destroyed.")
        embed.add_field(name="You get", value=entry.get("refund_preview") or "Nothing.", inline=False)
        embed.set_footer(text="Once it's recycled it can't be undone.")
        return embed

    # ---- navigation -----------------------------------------------------------------------------

    async def _redraw(self, interaction: discord.Interaction):
        self.sync_controls()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def prev_item_page(self, interaction: discord.Interaction):
        self.item_page = max(0, self.item_page - 1)
        self.detail_mode, self.selected_entry_key = False, None
        await self._redraw(interaction)

    async def next_item_page(self, interaction: discord.Interaction):
        category = self.selected_category()
        if category and (self.item_page + 1) * INVENTORY_PAGE < len(category.get("entries", [])):
            self.item_page += 1
        self.detail_mode, self.selected_entry_key = False, None
        await self._redraw(interaction)

    async def back_to_list(self, interaction: discord.Interaction):
        self.detail_mode, self.confirm = False, None
        await self._redraw(interaction)

    async def refresh_inventory(self, interaction: discord.Interaction):
        await self.reload_categories()
        await self._redraw(interaction)

    async def reload_categories(self):
        self.categories = await self.cog._fetch_inventory_categories(self.ctx.author.id)
        if self.selected_key != INVENTORY_HOME and self.selected_category() is None:
            self.selected_key, self.item_page, self.detail_mode, self.selected_entry_key = INVENTORY_HOME, 0, False, None
        category = self.selected_category()
        entries = category.get("entries", []) if category else []
        self.item_page = min(self.item_page, max(0, (len(entries) - 1) // INVENTORY_PAGE))
        if self.selected_entry_key and not any(e["entry_key"] == self.selected_entry_key for e in entries):
            self.selected_entry_key, self.detail_mode = None, False

    def _restore_selected_entry(self, entry_key: str | None):
        category = self.selected_category()
        if entry_key and category and any(e["entry_key"] == entry_key for e in category.get("entries", [])):
            self.detail_mode, self.selected_entry_key = True, entry_key
        else:
            self.detail_mode, self.selected_entry_key = False, None

    async def _after_action(self, interaction: discord.Interaction, entry_key: str | None, message: str | None):
        """Reload, stay on the item if it's still there, and tell the player how it went (only they see it)."""
        await self.reload_categories()
        self._restore_selected_entry(entry_key)
        self.sync_controls()
        if interaction.message:
            await interaction.message.edit(embed=self.build_embed(), view=self)
        if message:
            await interaction.followup.send(message, ephemeral=True)

    # ---- actions ----------------------------------------------------------------------------------

    async def ask_drink(self, interaction: discord.Interaction):
        entry = self.selected_entry()
        if not entry or entry["kind"] != "elixir":
            return await interaction.response.send_message("Open an elixir first.", ephemeral=True)
        problem = self.drink_problem(entry)
        if problem:
            return await interaction.response.send_message(problem, ephemeral=True)
        self.confirm = {"action": "drink", "entry_key": entry["entry_key"]}
        await self._redraw(interaction)

    async def ask_recycle(self, interaction: discord.Interaction):
        entry = self.selected_entry()
        if not entry or entry["kind"] != "amulet":
            return await interaction.response.send_message("Open an amulet first.", ephemeral=True)
        if not entry.get("recycle_enabled"):
            return await interaction.response.send_message("This amulet can't be recycled right now.", ephemeral=True)
        self.confirm = {"action": "recycle", "entry_key": entry["entry_key"]}
        await self._redraw(interaction)

    async def cancel_action(self, interaction: discord.Interaction):
        self.confirm = None
        await self._redraw(interaction)

    async def confirm_action(self, interaction: discord.Interaction):
        action, self.confirm = self.confirm, None
        entry = self.selected_entry()
        if not action or not entry or entry["entry_key"] != action["entry_key"]:
            return await self._redraw(interaction)
        await interaction.response.defer(ephemeral=True)
        if action["action"] == "drink":
            elixir_cog = self.ctx.bot.get_cog("Elixirs")
            if elixir_cog is None:
                message = "Elixirs are unavailable right now."
            else:
                _ok, message = await elixir_cog.drink_elixir(self.ctx.author.id, entry["elixir_id"], entry["quality"])
        else:
            _ok, message = await self.cog._recycle_inventory_amulet(self.ctx.author.id, int(entry["amulet_id"]))
        await self._after_action(interaction, entry["entry_key"], message)

    async def equip_selected_amulet(self, interaction: discord.Interaction):
        entry = self.selected_entry()
        if not entry or entry["kind"] != "amulet":
            return await interaction.response.send_message("Open an amulet first.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        message = await self.cog._equip_inventory_amulet(self.ctx.author.id, int(entry["amulet_id"]))
        await self._after_action(interaction, entry["entry_key"], message)

    async def unequip_selected_amulet(self, interaction: discord.Interaction):
        entry = self.selected_entry()
        if not entry or entry["kind"] != "amulet":
            return await interaction.response.send_message("Open an amulet first.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        message = await self.cog._unequip_inventory_amulet(self.ctx.author.id, int(entry["amulet_id"]))
        await self._after_action(interaction, entry["entry_key"], message)

    async def consume_selected_potion(self, interaction: discord.Interaction):
        entry = self.selected_entry()
        if not entry or entry["kind"] != "potion":
            return await interaction.response.send_message("Open a potion first.", ephemeral=True)
        if not entry.get("button_enabled"):
            return await interaction.response.send_message(entry.get("button_note") or "This can't be used from here.", ephemeral=True)
        if entry.get("requires_target"):
            return await interaction.response.send_modal(InventoryTargetConsumeModal(self, entry))
        await interaction.response.defer(ephemeral=True)
        _ok, message = await self.cog._invoke_consume_from_inventory(self.ctx, str(entry["consume_key"]))
        await self._after_action(interaction, entry["entry_key"], message)

    async def open_armory(self, interaction: discord.Interaction):
        command = self.ctx.bot.get_command("armory")
        if command is None:
            return await interaction.response.send_message("The armory is unavailable.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(command)

    async def open_loadouts(self, interaction: discord.Interaction):
        command = self.ctx.bot.get_command("preset")
        if command is None:
            return await interaction.response.send_message("Loadouts are unavailable.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(command)

    async def close_inventory(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=None)
        self.stop()

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not self._is_allowed_user(interaction.user.id):
            await interaction.response.send_message("This inventory isn't yours.", ephemeral=True)
            return False
        return True


class PlayerSettingsView(discord.ui.View):
    """One place for the user preferences that were previously separate commands."""

    def __init__(self, ctx, profile_cog, *, profile_old, hp_bar_style, pve_splices, pve_default,
                 has_ingame_character=False, show_ingame_character=True):
        super().__init__(timeout=300)
        self.ctx = ctx
        self.profile_cog = profile_cog
        self.author_id = int(ctx.author.id)
        self.profile_old = bool(profile_old)
        self.hp_bar_style = str(hp_bar_style or "normal")
        self.pve_splices = bool(pve_splices)
        self.pve_default = pve_default
        self.has_ingame_character = has_ingame_character
        self.show_ingame_character = show_ingame_character
        if not has_ingame_character:
            self.remove_item(self.ingame_character_button)
        self.message = None
        self.sync_buttons()

    @classmethod
    async def create(cls, ctx, profile_cog):
        battles = ctx.bot.get_cog("Battles")
        async with ctx.bot.pool.acquire() as conn:
            profile_old = await conn.fetchval(
                'SELECT profilestyle FROM profile WHERE "user"=$1;', ctx.author.id
            )
            show_ingame_character = await conn.fetchval(
                'SELECT show_ingame_character FROM profile WHERE "user"=$1;', ctx.author.id
            )
            has_ingame_character = await conn.fetchval(
                'SELECT EXISTS (SELECT 1 FROM tiamat_players WHERE profile_user=$1 '
                'AND octet_length(charimg)>0);', ctx.author.id
            )
        if battles:
            hp_bar_style = await battles._get_user_hp_bar_style(ctx.author.id)
            pve_splices = await battles._get_user_pve_splice_toggle(ctx.author.id)
            default_id = await battles._get_user_pve_default_location_id(ctx.author.id)
            default_location = battles._get_pve_location_by_id(default_id) if default_id else None
            pve_default = default_location["name"] if default_location else None
        else:
            hp_bar_style = "normal"
            pve_splices = False
            pve_default = None
        return cls(
            ctx,
            profile_cog,
            profile_old=profile_old,
            hp_bar_style=hp_bar_style,
            pve_splices=pve_splices,
            pve_default=pve_default,
            has_ingame_character=has_ingame_character,
            show_ingame_character=show_ingame_character is not False,
        )

    def sync_buttons(self):
        self.ingame_character_button.label = f"In-game Character: {'On' if self.show_ingame_character else 'Off'}"
        self.ingame_character_button.style = (
            discord.ButtonStyle.success if self.show_ingame_character else discord.ButtonStyle.secondary
        )
        self.profile_style_button.label = "Profile: Old" if self.profile_old else "Profile: New"
        self.battle_bars_button.label = f"HP Bars: {self.hp_bar_style.replace('_', ' ').title()}"
        self.pve_splices_button.label = f"PvE Splices: {'On' if self.pve_splices else 'Off'}"

    def build_embed(self, notice: str | None = None):
        description = "Change your account preferences below. Changes save immediately."
        if notice:
            description = f"✅ {notice}\n\n{description}"
        embed = discord.Embed(
            title="⚙️ Player Settings",
            description=description,
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Profile",
            value=(
                f"Display style: **{'Old' if self.profile_old else 'New'}**\n"
                "Use **Profile Layout** for element positioning."
                + (f"\nIn-game character on RPG profile: **{'On' if self.show_ingame_character else 'Off'}**"
                   if self.has_ingame_character else "")
            ),
            inline=False,
        )
        embed.add_field(
            name="Battles & PvE",
            value=(
                f"HP bars: **{self.hp_bar_style.replace('_', ' ').title()}**\n"
                f"Splice monsters: **{'On' if self.pve_splices else 'Off'}**\n"
                f"Default location: **{self.pve_default or 'None'}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Game Menus",
            value="Open roulette settings or the PvE location picker from this panel.",
            inline=False,
        )
        embed.set_footer(text="Existing profilepref, battlebars, pvesplice, and pvedefault commands still work.")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This settings panel is not yours.", ephemeral=True)
            return False
        return True

    async def refresh_message(self, interaction, notice=None):
        self.sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(notice), view=self)

    @discord.ui.button(label="Profile: New", style=discord.ButtonStyle.primary, row=0)
    async def profile_style_button(self, interaction, button):
        self.profile_old = not self.profile_old
        await self.ctx.bot.pool.execute(
            'UPDATE profile SET profilestyle=$1 WHERE "user"=$2;',
            self.profile_old,
            self.author_id,
        )
        await self.refresh_message(interaction, "Profile display style updated.")

    @discord.ui.button(label="In-game Character", style=discord.ButtonStyle.success, row=2)
    async def ingame_character_button(self, interaction, button):
        enabled = await self.ctx.bot.pool.fetchval(
            'UPDATE profile SET show_ingame_character=NOT show_ingame_character '
            'WHERE "user"=$1 AND EXISTS (SELECT 1 FROM tiamat_players '
            'WHERE profile_user=$1 AND octet_length(charimg)>0) '
            'RETURNING show_ingame_character;', self.author_id
        )
        if enabled is None:
            return await interaction.response.send_message(
                "Save a character in-game before changing this setting.", ephemeral=True
            )
        self.show_ingame_character = enabled
        await self.refresh_message(interaction, "In-game character visibility saved. Open your RPG profile to see the change.")

    @discord.ui.button(label="HP Bars", style=discord.ButtonStyle.primary, row=0)
    async def battle_bars_button(self, interaction, button):
        battles = self.ctx.bot.get_cog("Battles")
        if not battles:
            return await interaction.response.send_message("Battle settings are unavailable.", ephemeral=True)
        cycle = ["normal", "colorful", "team"]
        index = cycle.index(self.hp_bar_style) if self.hp_bar_style in cycle else 0
        self.hp_bar_style = cycle[(index + 1) % len(cycle)]
        await battles._set_user_hp_bar_style(self.author_id, self.hp_bar_style)
        await self.refresh_message(interaction, "Battle HP-bar style updated.")

    @discord.ui.button(label="PvE Splices", style=discord.ButtonStyle.primary, row=0)
    async def pve_splices_button(self, interaction, button):
        battles = self.ctx.bot.get_cog("Battles")
        if not battles:
            return await interaction.response.send_message("PvE settings are unavailable.", ephemeral=True)
        self.pve_splices = not self.pve_splices
        await battles._set_user_pve_splice_toggle(self.author_id, self.pve_splices)
        await self.refresh_message(interaction, "PvE splice pool preference updated.")

    @discord.ui.button(label="Choose PvE Default", style=discord.ButtonStyle.secondary, row=1)
    async def pve_default_button(self, interaction, button):
        battles = self.ctx.bot.get_cog("Battles")
        command = self.ctx.bot.get_command("pvedefault")
        if not battles or not command:
            return await interaction.response.send_message("PvE location settings are unavailable.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(command)

    @discord.ui.button(label="Roulette Settings", style=discord.ButtonStyle.secondary, row=1)
    async def roulette_button(self, interaction, button):
        command = self.ctx.bot.get_command("rrsettings")
        if not command:
            return await interaction.response.send_message("Roulette settings are unavailable.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(command)

    @discord.ui.button(label="Profile Layout", style=discord.ButtonStyle.secondary, row=1)
    async def profile_layout_button(self, interaction, button):
        command = self.ctx.bot.get_command("profilecustom")
        if not command:
            return await interaction.response.send_message("Profile customization is unavailable.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(command)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, row=2)
    async def close_button(self, interaction, button):
        await interaction.response.edit_message(view=None)
        self.stop()

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.HTTPException):
                pass


class StatPointConfirmView(discord.ui.View):
    def __init__(self, parent: "StatPointsView", stat_key: str, amount: int):
        super().__init__(timeout=60)
        self.parent = parent
        self.stat_key = stat_key
        self.amount = amount

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.parent.author_id:
            await interaction.response.send_message("This allocation is not yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm Allocation", style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        ok, message, snapshot = await self.parent.cog._allocate_stat_points(
            self.parent.author_id,
            self.stat_key,
            self.amount,
        )
        if ok and snapshot:
            self.parent.snapshot = snapshot
            if self.parent.message:
                await self.parent.message.edit(embed=self.parent.build_embed(), view=self.parent)
        await interaction.response.edit_message(content=message, embed=None, view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Allocation cancelled.", embed=None, view=None)
        self.stop()


class StatPointAllocationModal(discord.ui.Modal):
    def __init__(self, parent: "StatPointsView", stat_key: str):
        super().__init__(title=f"Allocate {stat_key.title()} Points")
        self.parent = parent
        self.stat_key = stat_key
        self.amount = discord.ui.TextInput(
            label=f"Amount (available: {parent.snapshot['statpoints']})",
            default="1",
            max_length=8,
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amount = int(str(self.amount.value))
        except ValueError:
            return await interaction.response.send_message("Amount must be a whole number.", ephemeral=True)
        available = int(self.parent.snapshot["statpoints"])
        if amount <= 0 or amount > available:
            return await interaction.response.send_message(
                f"Choose an amount from 1 to {available}.", ephemeral=True
            )
        column = {"attack": "statatk", "defense": "statdef", "health": "stathp"}[self.stat_key]
        current = int(self.parent.snapshot[column])
        embed = discord.Embed(
            title="Confirm Stat Allocation",
            description=f"Allocate **{amount}** point(s) to **{self.stat_key.title()}**?",
            color=discord.Color.gold(),
        )
        embed.add_field(name="Before", value=f"{self.stat_key.title()}: {current}\nUnused: {available}")
        embed.add_field(name="After", value=f"{self.stat_key.title()}: {current + amount}\nUnused: {available - amount}")
        await interaction.response.send_message(
            embed=embed,
            view=StatPointConfirmView(self.parent, self.stat_key, amount),
            ephemeral=True,
        )


class StatPointsView(discord.ui.View):
    def __init__(self, cog: "Profile", ctx, snapshot):
        super().__init__(timeout=300)
        self.cog = cog
        self.ctx = ctx
        self.author_id = int(ctx.author.id)
        self.snapshot = dict(snapshot)
        self.message = None

    def build_embed(self):
        embed = discord.Embed(
            title="📊 Stat Point Allocation",
            description=f"You have **{int(self.snapshot['statpoints'])}** unused stat point(s).",
            color=discord.Color.blue(),
        )
        embed.add_field(name="Attack", value=str(int(self.snapshot["statatk"])), inline=True)
        embed.add_field(name="Defense", value=str(int(self.snapshot["statdef"])), inline=True)
        embed.add_field(name="Health", value=str(int(self.snapshot["stathp"])), inline=True)
        embed.add_field(
            name="Per Point",
            value=f"Attack: **+{rpgtools.STAT_ATTACK_DEFENSE_PER_POINT}** • Defense: **+{rpgtools.STAT_ATTACK_DEFENSE_PER_POINT}** • Health: **+{rpgtools.STAT_HEALTH_PER_POINT}**",
            inline=False,
        )
        embed.set_footer(text="Choose a stat, enter an amount, then review the before/after preview.")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This stat panel is not yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Allocate Attack", style=discord.ButtonStyle.danger)
    async def attack(self, interaction, button):
        await interaction.response.send_modal(StatPointAllocationModal(self, "attack"))

    @discord.ui.button(label="Allocate Defense", style=discord.ButtonStyle.primary)
    async def defense(self, interaction, button):
        await interaction.response.send_modal(StatPointAllocationModal(self, "defense"))

    @discord.ui.button(label="Allocate Health", style=discord.ButtonStyle.success)
    async def health(self, interaction, button):
        await interaction.response.send_modal(StatPointAllocationModal(self, "health"))

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary)
    async def close(self, interaction, button):
        await interaction.response.edit_message(view=None)
        self.stop()


class PresetSelect(discord.ui.Select):
    def __init__(self, manager: "PresetManagerView"):
        options = [
            discord.SelectOption(
                label=str(row["preset_id"])[:100],
                value=str(row["preset_id"]),
                description=manager.describe_row(row)[:100],
                default=str(row["preset_id"]) == manager.selected_id,
            )
            for row in manager.rows[:25]
        ]
        super().__init__(
            placeholder="Choose a saved loadout",
            options=options or [discord.SelectOption(label="No loadouts saved", value="__none__")],
            disabled=not options,
            row=0,
        )
        self.manager = manager

    async def callback(self, interaction: discord.Interaction):
        if not await _require_armory_owner(
            self.manager.ctx, interaction, "This loadout manager is not yours."
        ):
            return
        if self.values[0] == "__none__":
            return await interaction.response.defer()
        self.manager.selected_id = self.values[0]
        self.manager.rebuild_components()
        await interaction.response.edit_message(embed=self.manager.build_embed(), view=self.manager)


class PresetNameModal(discord.ui.Modal):
    def __init__(self, manager: "PresetManagerView", *, action: str, mode: str = "items"):
        title = "Rename Loadout" if action == "rename" else "Save Current Loadout"
        super().__init__(title=title)
        self.manager = manager
        self.action = action
        self.mode = mode
        self.name_input = discord.ui.TextInput(
            label="Loadout name",
            default=manager.selected_id if action == "rename" and manager.selected_id else None,
            placeholder="Example: raid_build",
            min_length=1,
            max_length=30,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await _require_armory_owner(
            self.manager.ctx, interaction, "This loadout manager is not yours."
        ):
            return
        name = str(self.name_input.value).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            return await interaction.response.send_message(
                "Use only letters, numbers, `_`, or `-` in loadout names.",
                ephemeral=True,
            )
        await interaction.response.defer()
        if self.action == "rename":
            old_name = self.manager.selected_id
            if not old_name:
                return await interaction.followup.send("Select a loadout first.", ephemeral=True)
            async with self.manager.cog.bot.pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT 1 FROM presets WHERE user_id=$1 AND preset_id=$2;",
                    self.manager.author_id,
                    name,
                )
                if exists and name != old_name:
                    return await interaction.followup.send("A loadout with that name already exists.", ephemeral=True)
                await conn.execute(
                    "UPDATE presets SET preset_id=$1 WHERE user_id=$2 AND preset_id=$3;",
                    name,
                    self.manager.author_id,
                    old_name,
                )
            self.manager.selected_id = name
            await interaction.followup.send(f"Renamed **{old_name}** to **{name}**.", ephemeral=True)
        else:
            await self.manager.ctx.invoke(
                self.manager.cog.preset_create,
                preset_id=name,
                mode=self.mode,
            )
            self.manager.selected_id = name
        await self.manager.reload()
        self.manager.rebuild_components()
        if interaction.message:
            await interaction.message.edit(embed=self.manager.build_embed(), view=self.manager)


class PresetDeleteConfirmView(discord.ui.View):
    def __init__(self, manager: "PresetManagerView", preset_id: str):
        super().__init__(timeout=45)
        self.manager = manager
        self.preset_id = preset_id

    async def interaction_check(self, interaction):
        return await _require_armory_owner(
            self.manager.ctx, interaction, "This confirmation is not yours."
        )

    @discord.ui.button(label="Delete Loadout", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        await interaction.response.defer()
        await self.manager.ctx.invoke(self.manager.cog.preset_delete, preset_id=self.preset_id)
        if self.manager.selected_id == self.preset_id:
            self.manager.selected_id = None
        await self.manager.reload()
        self.manager.rebuild_components()
        if self.manager.message:
            await self.manager.message.edit(embed=self.manager.build_embed(), view=self.manager)
        await interaction.edit_original_response(content=f"Deleted **{self.preset_id}**.", view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Deletion cancelled.", view=None)
        self.stop()


class PresetManagerView(discord.ui.View):
    def __init__(self, cog: "Profile", ctx, rows, max_slots: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.ctx = ctx
        self.author_id = int(ctx.author.id)
        self.rows = list(rows)
        self.max_slots = max_slots
        self.selected_id = str(self.rows[0]["preset_id"]) if self.rows else None
        self.message = None
        self.rebuild_components()

    @classmethod
    async def create(cls, cog, ctx):
        async with cog.bot.pool.acquire() as conn:
            await cog.sanitize_presets_for_user(ctx.author.id, conn=conn)
            rows = await conn.fetch(
                "SELECT preset_id, item_ids, gear_ids FROM presets WHERE user_id=$1 ORDER BY preset_id;",
                ctx.author.id,
            )
            max_slots = await cog.get_preset_limit(conn, ctx.author.id)
        return cls(cog, ctx, rows, max_slots)

    async def reload(self):
        async with self.cog.bot.pool.acquire() as conn:
            await self.cog.sanitize_presets_for_user(self.author_id, conn=conn)
            self.rows = list(await conn.fetch(
                "SELECT preset_id, item_ids, gear_ids FROM presets WHERE user_id=$1 ORDER BY preset_id;",
                self.author_id,
            ))
            self.max_slots = await self.cog.get_preset_limit(conn, self.author_id)
        ids = {str(row["preset_id"]) for row in self.rows}
        if self.selected_id not in ids:
            self.selected_id = str(self.rows[0]["preset_id"]) if self.rows else None

    def selected_row(self):
        return next((row for row in self.rows if str(row["preset_id"]) == self.selected_id), None)

    def describe_row(self, row):
        item_ids, has_amulet, amulet_id = self.cog._split_preset_saved_ids(row["item_ids"] or [])
        amulet = "no amulet state"
        if has_amulet:
            amulet = f"amulet {amulet_id}" if amulet_id else "amulet unequipped"
        text = f"{len(item_ids)} gear item(s) • {amulet}"
        if self.cog._armory_open() and row["gear_ids"]:
            text += f" • {len(row['gear_ids'])} armor piece(s)"
        return text

    def build_embed(self):
        embed = discord.Embed(
            title="🧰 Loadout Manager",
            description=f"Save and apply up to {self.max_slots} gear loadouts without typing item IDs.",
            color=discord.Color.blurple(),
        )
        if not self.rows:
            embed.add_field(name="No Loadouts", value="Use **Save Gear** or **Save Gear + Amulet** below.", inline=False)
        else:
            lines = []
            for row in self.rows:
                marker = "▶" if str(row["preset_id"]) == self.selected_id else "•"
                lines.append(f"{marker} **{row['preset_id']}** — {self.describe_row(row)}")
            embed.add_field(name=f"Saved ({len(self.rows)}/{self.max_slots})", value="\n".join(lines), inline=False)
        selected = self.selected_row()
        if selected:
            item_ids, has_amulet, amulet_id = self.cog._split_preset_saved_ids(selected["item_ids"] or [])
            embed.add_field(
                name=f"Selected: {selected['preset_id']}",
                value=(
                    f"Gear IDs: {', '.join(map(str, item_ids)) if item_ids else 'none'}\n"
                    f"Amulet: {amulet_id if has_amulet and amulet_id else ('unequipped' if has_amulet else 'not saved')}"
                    + (
                        f"\nArmor IDs: {', '.join(map(str, selected['gear_ids'])) if selected['gear_ids'] else 'none'}"
                        if self.cog._armory_open() else ""
                    )
                )[:1024],
                inline=False,
            )
        embed.set_footer(text="Applying Gear + Amulet only changes amulet state if that state was saved.")
        return embed

    def rebuild_components(self):
        self.clear_items()
        self.add_item(PresetSelect(self))
        has_selected = self.selected_row() is not None
        for label, style, callback, disabled, row in [
            ("Apply Gear", discord.ButtonStyle.success, self.apply_items, not has_selected, 1),
            ("Apply Gear + Amulet", discord.ButtonStyle.success, self.apply_all, not has_selected, 1),
            ("Save Gear", discord.ButtonStyle.primary, self.save_items, False, 2),
            ("Save Gear + Amulet", discord.ButtonStyle.primary, self.save_all, False, 2),
            ("Rename", discord.ButtonStyle.secondary, self.rename, not has_selected, 2),
            ("Delete", discord.ButtonStyle.danger, self.delete, not has_selected, 2),
            ("Unequip All", discord.ButtonStyle.secondary, self.unequip_all, False, 3),
            ("Refresh", discord.ButtonStyle.secondary, self.refresh, False, 3),
            ("Close", discord.ButtonStyle.secondary, self.close, False, 3),
        ]:
            button = discord.ui.Button(label=label, style=style, disabled=disabled, row=row)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction):
        return await _require_armory_owner(
            self.ctx, interaction, "This loadout manager is not yours."
        )

    async def _apply(self, interaction, mode):
        if not self.selected_id:
            return await interaction.response.send_message("Select a loadout first.", ephemeral=True)
        await interaction.response.defer()
        await self.ctx.invoke(self.cog.preset_use, preset_id=self.selected_id, mode=mode)
        await self.reload()
        self.rebuild_components()
        if interaction.message:
            await interaction.message.edit(embed=self.build_embed(), view=self)

    async def apply_items(self, interaction):
        await self._apply(interaction, "items")

    async def apply_all(self, interaction):
        await self._apply(interaction, "all")

    async def save_items(self, interaction):
        await interaction.response.send_modal(PresetNameModal(self, action="save", mode="items"))

    async def save_all(self, interaction):
        await interaction.response.send_modal(PresetNameModal(self, action="save", mode="all"))

    async def rename(self, interaction):
        await interaction.response.send_modal(PresetNameModal(self, action="rename"))

    async def delete(self, interaction):
        await interaction.response.send_message(
            f"Delete loadout **{self.selected_id}**?",
            view=PresetDeleteConfirmView(self, self.selected_id),
            ephemeral=True,
        )

    async def unequip_all(self, interaction):
        """Take off every worn weapon, shield, amulet, and armor piece. Saved loadouts are not touched."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.cog.unequip_everything(self.author_id)
            message = self.cog.unequip_everything_text(result)
        except Exception:
            _log.exception("Loadout Unequip All failed for %s", self.author_id)
            message = "Unequip All failed. Nothing was changed."
        await interaction.followup.send(message, ephemeral=True)

    async def refresh(self, interaction):
        await self.reload()
        self.rebuild_components()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def close(self, interaction):
        await interaction.response.edit_message(view=None)
        self.stop()


class Profile(commands.Cog):
    _PRESET_AMULET_MARKER_OFFSET = 1_000_000_000
    MAX_PRESETS = 6
    # Donator tiers get extra loadout slots; everyone else keeps MAX_PRESETS.
    PRESET_SLOTS_BY_TIER = {1: 7, 2: 8, 3: 9, 4: 12}
    _VETERAN_BADGE_IDS_PATH = Path("assets") / "data" / "veteran_badge_ids.txt"
    _AUTO_DEVELOPER_BADGE_IDS = frozenset(
        {
            295173706496475136,
        }
    )
    GOD_SHARD_ALIGNMENT_EMOJIS = {
        "Chaos": "<:ChaosShard:1472140674215444521>",
        "Evil": "<:EvilShard:1472140682759110716>",
        "Good": "<:GoodShard:1472140691667816479>",
    }

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._profile_font_cache = {}
        self._veteran_badge_ids = self._load_veteran_badge_ids()

    async def cog_load(self):
        await self._ensure_profile_xp_bigint()
        await ensure_theme_schema(self.bot.pool)
        await self._ensure_preset_gear_column()

    async def _ensure_preset_gear_column(self) -> None:
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """
                ALTER TABLE IF EXISTS presets
                ADD COLUMN IF NOT EXISTS gear_ids BIGINT[] NOT NULL DEFAULT '{}'
                """
            )

    def _armory_open(self) -> bool:
        cog = self.bot.get_cog("Equipment")
        return bool(cog and getattr(cog, "available", False) and getattr(cog, "schema_ready", False))

    async def _ensure_profile_xp_bigint(self) -> None:
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """
                ALTER TABLE IF EXISTS profile
                ALTER COLUMN "xp" TYPE BIGINT
                USING "xp"::BIGINT
                """
            )

    @staticmethod
    def _safe_int(value, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _safe_float(value, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _decimal_or_zero(value) -> Decimal:
        try:
            return Decimal(str(value or 0))
        except Exception:
            return Decimal("0")

    @classmethod
    def _format_stat_value(cls, value) -> str:
        number = cls._decimal_or_zero(value)
        if number == number.to_integral_value():
            return f"{int(number):,}"
        rounded = number.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        return f"{float(rounded):,.1f}"

    @classmethod
    def _rounded_stat_int(cls, value) -> int:
        return int(
            cls._decimal_or_zero(value).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
        )

    @classmethod
    def _effective_item_damage(cls, item) -> Decimal:
        if not item:
            return Decimal("0")
        return cls._decimal_or_zero(item.get("effective_damage", item.get("damage", 0)))

    @classmethod
    def _effective_item_armor(cls, item) -> Decimal:
        if not item:
            return Decimal("0")
        return cls._decimal_or_zero(item.get("effective_armor", item.get("armor", 0)))

    @classmethod
    def _effective_item_primary_stat(cls, item) -> Decimal:
        damage = cls._effective_item_damage(item)
        armor = cls._effective_item_armor(item)
        return damage if damage > 0 else armor

    def _profile_item_tuple(self, item):
        if not item:
            return None
        return (
            item.get("type"),
            item.get("name"),
            self._format_stat_value(self._effective_item_primary_stat(item)),
        )

    async def _apply_item_progression_to_items(
        self,
        user_id: int,
        items,
        *,
        conn=None,
    ) -> list[dict]:
        item_rows = [dict(item) for item in (items or [])]
        item_ids = [
            int(item["id"])
            for item in item_rows
            if item.get("id") is not None
        ]
        if not item_ids:
            return item_rows

        local = conn is None
        if local:
            conn = await self.bot.pool.acquire()
        try:
            star_map: dict[int, int] = {}
            soulbound_item_id: int | None = None
            soulbound_level = 0

            star_table_exists = await conn.fetchval(
                "SELECT to_regclass('public.starforged_items') IS NOT NULL;"
            )
            if star_table_exists:
                star_rows = await conn.fetch(
                    """
                    SELECT item_id, stars
                    FROM starforged_items
                    WHERE item_id = ANY($1)
                    """,
                    item_ids,
                )
                star_map = {
                    int(row["item_id"]): int(row["stars"] or 0)
                    for row in star_rows
                }

            soulbound_table_exists = await conn.fetchval(
                "SELECT to_regclass('public.soulbound') IS NOT NULL;"
            )
            if soulbound_table_exists:
                soulbound_row = await conn.fetchrow(
                    """
                    SELECT item_id, xp
                    FROM soulbound
                    WHERE user_id = $1 AND item_id = ANY($2)
                    """,
                    int(user_id),
                    item_ids,
                )
                if soulbound_row:
                    soulbound_item_id = int(soulbound_row["item_id"])
                    soulbound_level = soulbound_level_from_xp(soulbound_row["xp"])

            for item in item_rows:
                item_id = int(item.get("id") or 0)
                item_soulbound_level = (
                    soulbound_level if item_id == soulbound_item_id else 0
                )
                effective_damage, effective_armor, bonus_pct = apply_item_progression_bonus(
                    item.get("damage", 0),
                    item.get("armor", 0),
                    stars=star_map.get(item_id, 0),
                    soulbound_level=item_soulbound_level,
                )
                item["base_damage"] = item.get("damage", 0)
                item["base_armor"] = item.get("armor", 0)
                item["effective_damage"] = effective_damage
                item["effective_armor"] = effective_armor
                item["progression_bonus_pct"] = bonus_pct
                item["starforge_stars"] = star_map.get(item_id, 0)
                item["soulbound_level"] = item_soulbound_level
            return item_rows
        except Exception:
            return item_rows
        finally:
            if local:
                await self.bot.pool.release(conn)

    @staticmethod
    def _compact_number(value: int) -> str:
        number = int(value)
        units = (
            (1_000_000_000_000, "T"),
            (1_000_000_000, "B"),
            (1_000_000, "M"),
            (1_000, "K"),
        )
        for amount, suffix in units:
            if abs(number) >= amount:
                compact = number / amount
                if compact >= 100:
                    return f"{compact:.0f}{suffix}"
                if compact >= 10:
                    return f"{compact:.1f}{suffix}"
                return f"{compact:.2f}{suffix}"
        return f"{number:,}"

    @staticmethod
    def _badge_from_db_value(raw_badges) -> Badge:
        if raw_badges is None:
            return Badge(0)
        try:
            return Badge.from_db(raw_badges)
        except Exception:
            return Badge(0)

    def _load_veteran_badge_ids(self) -> frozenset[int]:
        path = self._VETERAN_BADGE_IDS_PATH
        if not path.exists():
            return frozenset()

        loaded_ids: set[int] = set()
        try:
            with path.open("r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.isdigit():
                        loaded_ids.add(int(line))
        except OSError:
            return frozenset()

        return frozenset(loaded_ids)

    async def _sync_auto_profile_badges(
        self,
        *,
        user_id: int,
        badges_raw,
        profile_xp=None,
        conn,
    ) -> Badge:
        current_badges = self._badge_from_db_value(badges_raw)
        managed_badges = Badge.GAME_MASTER | Badge.GOD | Badge.FAVORED_BY_THE_SEVEN

        dynamic_badges = Badge(0)
        xp_value = self._safe_int(profile_xp, 0)
        if profile_xp is None:
            xp_value = self._safe_int(
                await conn.fetchval(
                    'SELECT "xp" FROM profile WHERE "user" = $1;',
                    user_id,
                ),
                0,
            )
        gm_exists = await conn.fetchval(
            "SELECT 1 FROM game_masters WHERE user_id = $1;",
            user_id,
        )
        if gm_exists:
            dynamic_badges |= Badge.GAME_MASTER
        # Mirror utils.checks.is_god(): only actual god accounts in `gods` table.
        god_exists = await conn.fetchval(
            "SELECT 1 FROM gods WHERE user_id = $1;",
            user_id,
        )
        if god_exists:
            dynamic_badges |= Badge.GOD
        if user_id in self._veteran_badge_ids:
            dynamic_badges |= Badge.VETERAN
        if user_id in self._AUTO_DEVELOPER_BADGE_IDS:
            dynamic_badges |= Badge.DEVELOPER
        jury_title_unlocked = await conn.fetchval(
            "SELECT shop_title_unlocked FROM jurytower WHERE id = $1;",
            user_id,
        )
        if jury_title_unlocked:
            dynamic_badges |= Badge.FAVORED_BY_THE_SEVEN
        if rpgtools.xptolevel(xp_value) >= 100:
            dynamic_badges |= Badge.ETERNAL_SOVEREIGN

        synced_badges = (current_badges & ~managed_badges) | dynamic_badges
        if synced_badges != current_badges:
            await conn.execute(
                'UPDATE profile SET "badges" = $1 WHERE "user" = $2;',
                synced_badges.to_db(),
                user_id,
            )
        return synced_badges

    def _profile_font(self, size: int) -> ImageFont.FreeTypeFont:
        if size in self._profile_font_cache:
            return self._profile_font_cache[size]

        font_path_candidates = (
            Path("EightBitDragon-anqx.ttf"),
            Path("assets") / "EightBitDragon-anqx.ttf",
        )
        for font_path in font_path_candidates:
            if font_path.exists():
                try:
                    font = ImageFont.truetype(str(font_path), size=size)
                    self._profile_font_cache[size] = font
                    return font
                except OSError:
                    continue

        font = ImageFont.load_default()
        self._profile_font_cache[size] = font
        return font

    def _find_class_icon(self, icon_name: str) -> Optional[Path]:
        base = Path("assets") / "classes"
        if not icon_name:
            return None
        for ext in (".png", ".webp", ".jpg", ".jpeg"):
            candidate = base / f"{icon_name}{ext}"
            if candidate.exists():
                return candidate
        return None

    def _find_element_icon(self, element_name: str) -> Optional[Path]:
        base = Path("assets") / "elements"
        if not element_name:
            return None

        raw = str(element_name).strip()
        if not raw:
            return None

        normalized = raw.lower()
        aliases = {
            "lightning": "electric",
            "electricity": "electric",
            "nature": "earth",
        }
        normalized = aliases.get(normalized, normalized)

        preferred_stem = {
            "wind": "Wind",
            "electric": "Electric",
            "light": "Light",
            "dark": "Dark",
            "corrupted": "Corrupted",
            "earth": "Earth",
            "water": "Water",
            "fire": "Fire",
        }.get(normalized, raw.capitalize())

        direct_candidate = base / f"{preferred_stem}.png"
        if direct_candidate.exists():
            return direct_candidate

        if not base.exists():
            return None

        # Fallback to case-insensitive stem matching.
        for candidate in base.iterdir():
            if candidate.is_file() and candidate.suffix.lower() in {
                ".png",
                ".webp",
                ".jpg",
                ".jpeg",
            }:
                if candidate.stem.lower() == normalized:
                    return candidate
        return None

    async def _resolve_profile_target_user(self, ctx: Context, raw_target: Optional[str]):
        target = str(ctx.author.id) if not raw_target else raw_target.split()[0]
        id_pattern = re.compile(r"^\d{17,19}$")
        mention_pattern = re.compile(r"<@!?(\d{17,19})>")

        try:
            mention_match = mention_pattern.match(target)
            if mention_match:
                return await self.bot.fetch_user(int(mention_match.group(1)))

            if id_pattern.match(target):
                return await self.bot.fetch_user(int(target))

            async with self.bot.pool.acquire() as conn:
                user_id = await conn.fetchval(
                    'SELECT "user" FROM profile WHERE discordtag = $1',
                    target,
                )
            if user_id:
                return await self.bot.fetch_user(int(user_id))
        except Exception:
            return None

        return None

    async def _fetch_avatar_image(self, user: discord.User, size: int = 512) -> Image.Image:
        asset = user.display_avatar
        avatar_url = asset.url
        try:
            avatar_url = asset.replace(size=size, format="png").url
        except Exception:
            try:
                avatar_url = asset.with_size(size).with_format("png").url
            except Exception:
                avatar_url = asset.url

        try:
            async with self.bot.trusted_session.get(avatar_url) as resp:
                data = await resp.read()
                if resp.status == 200:
                    image = Image.open(BytesIO(data)).convert("RGBA")
                    return image
        except Exception:
            pass

        return Image.new("RGBA", (size, size), (44, 52, 68, 255))

    async def _build_profile_rpg_card(
        self,
        user: discord.User,
        profile,
        items,
        rank_money,
        rank_xp,
        guild_name: Optional[str],
        mission,
        pet_name: str,
        marriage_name: Optional[str],
        pet_data=None,
        raid_attack: Optional[float] = None,
        raid_defense: Optional[float] = None,
        total_health: Optional[float] = None,
        amulet_data=None,
        tiamat_player=None,
        theme_key: Optional[str] = None,
    ) -> BytesIO:
        theme = resolve_theme(theme_key or profile.get("prpg_theme")) or THEMES["classic"]
        width, height = 1660, 940
        canvas = Image.new("RGBA", (width, height), (58, 38, 22, 255))
        draw = ImageDraw.Draw(canvas)
        resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
        colors = {
            "panel": (74, 49, 30, 220),
            "panel_inner": (103, 72, 45, 180),
            "border": (198, 156, 90, 255),
            "border_dim": (132, 98, 54, 235),
            "text": (247, 231, 196, 255),
            "muted": (214, 186, 140, 255),
            "bar_bg": (65, 48, 34, 255),
        }

        if theme.classic:
            for y in range(height):
                t = y / max(1, height - 1)
                r = int(44 + (150 - 44) * t)
                g = int(30 + (111 - 30) * t)
                b = int(18 + (72 - 18) * t)
                draw.line([(0, y), (width, y)], fill=(r, g, b, 255))

            if hasattr(Image, "effect_noise"):
                try:
                    noise = Image.effect_noise((width, height), 14).convert("L")
                    tex = ImageOps.colorize(noise, (46, 31, 20), (170, 132, 86)).convert("RGBA")
                    tex.putalpha(42)
                    canvas.alpha_composite(tex)
                except Exception:
                    pass

            for path in (
                Path("assets") / "other" / "dragon.webp",
                Path("assets") / "other" / "dragon.jpg",
                Path("assets") / "other" / "dragon.jpeg",
            ):
                if path.exists():
                    try:
                        dragon = Image.open(path).convert("RGBA")
                        dragon = ImageOps.fit(dragon, (1060, 680), method=resample)
                        dragon = ImageOps.grayscale(dragon).convert("RGBA")
                        tint = Image.new("RGBA", dragon.size, (210, 166, 100, 255))
                        dragon = Image.blend(dragon, tint, 0.58)
                        dragon.putalpha(dragon.split()[3].point(lambda p: int(p * 0.18)))
                        canvas.alpha_composite(dragon, (480, 150))
                        break
                    except Exception:
                        continue

            draw.rounded_rectangle((24, 24, width - 24, height - 24), radius=34, fill=(39, 24, 14, 242), outline=colors["border"], width=4)
            draw.rounded_rectangle((40, 40, width - 40, height - 40), radius=30, outline=colors["border_dim"], width=2)

        else:
            canvas = theme_background(theme, (width, height))
            draw = ImageDraw.Draw(canvas)
            colors = theme.palette

        def card_font(size, role="body"):
            return self._profile_font(size) if theme.classic else theme_font(size, role)

        title_font = card_font(44, "heading")
        subtitle_font = card_font(24)
        heading_font = card_font(31, "heading")
        label_font = card_font(24)
        value_font = card_font(25, "heading")
        tiny_font = card_font(20)
        micro_font = card_font(19)

        def tw(text, font):
            box = draw.textbbox((0, 0), str(text), font=font)
            return max(0, box[2] - box[0])

        def clip(text, font, max_w):
            txt = str(text or "")
            if max_w <= 0 or tw(txt, font) <= max_w:
                return txt
            while txt and tw(f"{txt}...", font) > max_w:
                txt = txt[:-1]
            return f"{txt}..." if txt else "..."

        def panel(rect, title):
            x1, y1, x2, y2 = rect
            draw.rounded_rectangle(rect, radius=24, fill=colors["panel"], outline=colors["border_dim"], width=3)
            draw.rounded_rectangle((x1 + 4, y1 + 4, x2 - 4, y2 - 4), radius=20, outline=colors["panel_inner"], width=1)
            title_text = clip(title, heading_font, max(64, (x2 - x1) - (36 if theme.classic else 68)))
            draw.text((x1 + 18, y1 + 14), title_text, font=heading_font, fill=colors["border"])
            draw.line((x1 + 18, y1 + 56, x2 - 18, y1 + 56), fill=colors["border_dim"], width=2)
            if not theme.classic:
                draw_ornament(draw, x2 - 28, y1 + 31, 10, theme)
                draw.line((x1 + 24, y1 + 1, x1 + 90, y1 + 1), fill=theme.accent, width=2)

        left_rect = (56, 66, 390, 884)
        header_rect = (412, 66, 1268, 450)
        ledger_rect = (412, 470, 850, 884)
        gear_rect = (868, 470, 1268, 884)
        pet_rect = (1286, 66, width - 56, 884)
        panel(left_rect, "Hero Sigil")
        panel(header_rect, "Dragonforged Chronicle" if theme.classic else "Hero Chronicle")
        panel(ledger_rect, "Adventurer Ledger")
        panel(gear_rect, "Armory and Quests")
        panel(pet_rect, "Pet Status")

        xp_value = self._safe_int(profile.get("xp"), 0)
        level = int(rpgtools.xptolevel(xp_value))
        floor = rpgtools.xp_for_level(level)
        ceil = rpgtools.xp_for_level(level + 1)
        xp_progress = (
            0.0
            if ceil <= floor
            else max(0.0, min(1.0, (xp_value - floor) / (ceil - floor)))
        )
        luck_raw = float(profile.get("luck") or 0.3)
        luck_percent = 20.0 if luck_raw <= 0.3 else ((luck_raw - 0.3) / 1.2) * 80 + 20
        luck_percent = round(max(0.0, min(100.0, luck_percent)), 2)
        damage_total = sum(self._effective_item_damage(i) for i in items)
        armor_total = sum(self._effective_item_armor(i) for i in items)
        raid_attack_value = max(0, int(round(self._safe_float(raid_attack, float(damage_total)))))
        raid_defense_value = max(0, int(round(self._safe_float(raid_defense, float(armor_total)))))
        total_health_value = max(
            0,
            int(
                round(
                    self._safe_float(
                        total_health,
                        self._safe_float(profile.get("health"), 0.0),
                    )
                )
            ),
        )
        pvp_wins = self._safe_int(profile.get("pvpwins"), 0)
        money = self._safe_int(profile.get("money"), 0)
        # Power uses full raid-facing combat values. Attack/defense already include
        # equipped amulet bonuses from get_raidstats(), and total health includes HP
        # stat + level scaling + equipped amulet HP.
        attack_power = raid_attack_value
        defense_power = raid_defense_value
        health_power = total_health_value
        progression_power = int(luck_percent * 2) + level * 12 + pvp_wins * 2
        power = max(1, attack_power + defense_power + health_power + progression_power)
        rarity = "Mythic" if level >= 90 else "Legendary" if level >= 70 else "Epic" if level >= 50 else "Rare" if level >= 30 else "Adventurer"

        card_name = str(profile.get("name") or user.display_name)
        race_name = dragonkin.race_label(profile.get("race") or "Unknown", profile.get("cv"))
        is_dragonkin = profile.get("race") == dragonkin.RACE
        class_list = profile.get("class") or []
        if not isinstance(class_list, list):
            class_list = [str(class_list)]
        # A declared specialization replaces the class name at final evolution
        spec_cog = self.bot.get_cog("Specializations")
        if spec_cog:
            class_list = await spec_cog.get_spec_display_classes(user.id, class_list)
        classes = " / ".join([str(c) for c in class_list if c]) or "No Class"
        god_name = str(profile.get("god") or "No God")
        ascension = get_ascension_mantle(profile.get("ascension_mantle"))
        ascension_enabled = bool(profile.get("ascension_enabled", True))
        if ascension:
            ascension_title = f"{ascension.title} ({'Active' if ascension_enabled else 'Dormant'})"
        else:
            ascension_title = "Unclaimed"
        jury_title = str(profile.get("jury_title") or "").strip()

        avatar = await self._fetch_avatar_image(user, size=512)
        avatar = ImageOps.fit(avatar, (212, 212), method=resample)
        mask = Image.new("L", (212, 212), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 211, 211), fill=255)
        ring = Image.new("RGBA", (238, 238), (0, 0, 0, 0))
        rd = ImageDraw.Draw(ring)
        rd.ellipse((0, 0, 237, 237), fill=(255, 241, 209, 12), outline=colors["border"], width=6)
        rd.ellipse((13, 13, 224, 224), outline=colors["border_dim"], width=2)
        canvas.alpha_composite(ring, (102, 146))
        canvas.paste(avatar, (115, 159), mask)
        if not theme.classic:
            for ox, oy in ((221, 147), (221, 383), (103, 265), (339, 265)):
                draw_ornament(draw, ox, oy, 8, theme)

        draw.text((80, 404), clip(f"Level {level}  {rarity}", value_font, 286), font=value_font, fill=colors["border"])
        if is_dragonkin:
            dragonkin.draw_crest(draw, 91, 449, 22, profile.get("cv"))
            draw.text((108, 436), clip(race_name, tiny_font, 258), font=tiny_font, fill=colors["border"])
        else:
            draw.text((80, 436), clip(race_name, tiny_font, 286), font=tiny_font, fill=colors["muted"])
        if not theme.classic:
            draw.rounded_rectangle((80, 474, 366, 481), radius=3, fill=theme.background)
            if xp_progress > 0:
                draw.rounded_rectangle((80, 474, 80 + max(2, int(286 * xp_progress)), 481), radius=3, fill=theme.accent)
            draw.text((80, 486), f"{xp_progress:.0%} TO LEVEL {level + 1}", font=theme_font(14, "heading"), fill=theme.muted)
            ranks = f"XP #{rank_xp or '-'}  /  Wealth #{rank_money or '-'}"
            draw.text((80, 710), clip(ranks, tiny_font, 286), font=tiny_font, fill=theme.muted)
        badge_value = self._badge_from_db_value(profile.get("badges"))
        if badge_value:
            badge_lines = badge_value.to_profile_display_items(limit=6)
        else:
            badge_lines = ["No badges yet"]
        draw.text((80, 506), "Relics and Badges", font=label_font, fill=colors["border"])
        draw.multiline_text(
            (80, 542),
            "\n".join(badge_lines),
            font=tiny_font,
            fill=colors["muted"],
            spacing=6,
        )
        draw.text((80, 748), "Ascension", font=label_font, fill=colors["border"])
        draw.text((80, 784), clip(ascension_title, tiny_font, 286), font=tiny_font, fill=colors["muted"])

        draw.text((80, 852), f"ID {user.id}", font=tiny_font, fill=colors["muted"])

        right_hand, left_hand = None, None
        any_count = sum(1 for i in items if i.get("hand") == "any")
        if len(items) == 2 and any_count == 1 and items[0].get("hand") == "any":
            items = [items[1], items[0]]
        for i in items:
            h = i.get("hand")
            if h == "both":
                right_hand = left_hand = i
            elif h == "left":
                left_hand = i
            elif h == "right":
                right_hand = i
            elif h == "any":
                if not right_hand:
                    right_hand = i
                else:
                    left_hand = i

        # Optional Tiamat in-game character portrait. The source sheet uses the
        # same crop as the standalone preview: (50, 0) -> (94, 50). Inside
        # PRPG it is rendered at 3x so it fits naturally above the stat bars.
        ingame_character_rendered = False
        if profile.get("show_ingame_character", True) and tiamat_player and tiamat_player.get("charimg"):
            try:
                char_source = Image.open(
                    BytesIO(bytes(tiamat_player["charimg"]))
                ).convert("RGBA")
                char_sprite = char_source.crop((50, 0, 94, 50))
                char_sprite = char_sprite.resize((132, 150), Image.NEAREST)

                plaque_x = header_rect[0] + 22
                plaque_y = 132
                plaque_w = 154
                plaque_h = 204
                plaque_header_h = 44

                plaque_fill = (
                    (46, 31, 19, 245)
                    if theme.classic
                    else theme.background
                )
                sprite_fill = (
                    (30, 20, 13, 230)
                    if theme.classic
                    else theme.panel
                )

                draw.rounded_rectangle(
                    (plaque_x, plaque_y, plaque_x + plaque_w, plaque_y + plaque_h),
                    radius=14,
                    fill=plaque_fill,
                    outline=colors["border_dim"],
                    width=2,
                )
                draw.line(
                    (
                        plaque_x + 10,
                        plaque_y + plaque_header_h,
                        plaque_x + plaque_w - 10,
                        plaque_y + plaque_header_h,
                    ),
                    fill=colors["border"],
                    width=2,
                )

                ig_label_font = card_font(13, "heading")
                ig_name_font = card_font(17, "heading")
                ig_label = "In-Game Character"
                ig_name = str(tiamat_player.get("display_name") or card_name)

                label_text = clip(ig_label, ig_label_font, plaque_w - 18)
                name_text = clip(ig_name, ig_name_font, plaque_w - 18)
                draw.text(
                    (plaque_x + (plaque_w - tw(label_text, ig_label_font)) // 2, plaque_y + 5),
                    label_text,
                    font=ig_label_font,
                    fill=colors["muted"],
                )
                draw.text(
                    (plaque_x + (plaque_w - tw(name_text, ig_name_font)) // 2, plaque_y + 21),
                    name_text,
                    font=ig_name_font,
                    fill=colors["border"],
                )

                sprite_x = plaque_x + 11
                sprite_y = plaque_y + plaque_header_h + 5
                draw.rounded_rectangle(
                    (sprite_x - 2, sprite_y - 2, sprite_x + 133, sprite_y + 151),
                    radius=8,
                    fill=sprite_fill,
                    outline=colors["border_dim"],
                    width=1,
                )
                canvas.paste(char_sprite, (sprite_x, sprite_y), char_sprite)

                if not theme.classic:
                    draw_ornament(draw, plaque_x + 8, plaque_y + 22, 5, theme)
                    draw_ornament(draw, plaque_x + plaque_w - 8, plaque_y + 22, 5, theme)

                ingame_character_rendered = True
            except Exception:
                # Bad/missing image data must never stop PRPG from rendering.
                ingame_character_rendered = False

        icon_size, icon_gap = 74, 10
        display_right = right_hand or left_hand
        display_left = left_hand if right_hand else None
        element_slots = [display_right, display_left]
        equipped_elements = []
        for weapon_item in element_slots:
            if not weapon_item:
                continue
            raw = str(weapon_item.get("element") or "").strip().lower()
            if raw:
                equipped_elements.append(raw)
        one_unique_element = len(set(equipped_elements)) == 1 and bool(equipped_elements)
        icon_count = len(element_slots)
        icon_start = header_rect[2] - 22 - (icon_size * icon_count + icon_gap * (icon_count - 1))
        name_x = header_rect[0] + (194 if ingame_character_rendered else 22)
        name_max = max(80, icon_start - name_x - 20)
        draw.text((name_x, 150), clip(card_name, title_font, name_max), font=title_font, fill=colors["text"])
        draw.text((name_x, 208), clip(f"{race_name} | {classes}", subtitle_font, name_max), font=subtitle_font, fill=colors["muted"])
        stars = max(1, min(5, math.ceil(level / 20)))
        ribbon = clip(f"{rarity} Tier {'*' * stars}", label_font, 420)
        rw = tw(ribbon, label_font) + 34
        draw.rounded_rectangle((name_x, 250, name_x + rw, 294), radius=16, fill=((164, 120, 64, 245) if theme.classic else theme.background), outline=colors["border"], width=2)
        draw.text((name_x + 16, 260), ribbon, font=label_font, fill=colors["text"])
        # Patron tier and Server Booster pills. Nothing is drawn for everyone else.
        supporter_pills = pills_for(profile.get("supporter"))
        if supporter_pills:
            draw_supporter_pills(
                draw,
                supporter_pills,
                name_x + rw,
                250,
                44,
                header_rect[2] - 22,
                card_font(21, "heading"),
            )
        draw.text((name_x, 310), clip(f"Power {power:,}", value_font, 390), font=value_font, fill=colors["border"])
        draw.text((844, 310), clip(f"Luck Blessing {luck_percent:.2f}%", value_font, 390), font=value_font, fill=colors["muted"])

        for idx, weapon_item in enumerate(element_slots):
            raw_element = str(weapon_item.get("element") if weapon_item else "").strip()
            if raw_element:
                element_key = raw_element.lower()
                element_name = "Nature" if element_key == "earth" else element_key.capitalize()
            else:
                element_name = "Unknown"
            x = icon_start + idx * (icon_size + icon_gap)
            slot = (x, 146, x + icon_size, 146 + icon_size)
            draw.rounded_rectangle(slot, radius=14, fill=((70, 48, 28, 220) if theme.classic else theme.background), outline=colors["border_dim"], width=2)
            if one_unique_element and idx == 1:
                pad = 18
                x1, y1 = x + pad, 146 + pad
                x2, y2 = x + icon_size - pad, 146 + icon_size - pad
                # Draw a crisp outlined X so the placeholder is consistent across fonts.
                draw.line((x1, y1, x2, y2), fill=(72, 16, 16, 255), width=10)
                draw.line((x2, y1, x1, y2), fill=(72, 16, 16, 255), width=10)
                draw.line((x1, y1, x2, y2), fill=(214, 42, 42, 255), width=6)
                draw.line((x2, y1, x1, y2), fill=(214, 42, 42, 255), width=6)
                continue
            icon_path = self._find_element_icon(element_name)
            if icon_path:
                try:
                    icon = Image.open(icon_path).convert("RGBA")
                    icon = ImageOps.fit(icon, (icon_size - 12, icon_size - 12), method=resample)
                    canvas.paste(icon, (x + 6, 152), icon)
                except Exception:
                    draw.text((x + 25, 170), (element_name[:1] or "?").upper(), font=heading_font, fill=colors["text"])
            else:
                draw.text((x + 25, 170), (element_name[:1] or "?").upper(), font=heading_font, fill=colors["text"])

        def stat_bar(x, y, w, label, value, ratio, color):
            v = clip(value, tiny_font, 120)
            draw.text((x, y), clip(label, label_font, w - 120), font=label_font, fill=colors["muted"])
            draw.text((x + w - tw(v, tiny_font), y + 3), v, font=tiny_font, fill=colors["text"])
            by = y + 28
            draw.rounded_rectangle((x, by, x + w, by + 16), radius=8, fill=colors["bar_bg"], outline=colors["border_dim"], width=1)
            fw = int(max(0.0, min(1.0, ratio)) * (w - 2))
            if fw > 0:
                draw.rounded_rectangle((x + 1, by + 1, x + 1 + fw, by + 15), radius=7, fill=color)

        stat_bar(434, 340, 390, "Level", f"{level}", level / 100.0, ((178, 133, 70, 255) if theme.classic else theme.accent))
        stat_bar(844, 340, 390, "Attack", f"{raid_attack_value:,}", min(1.0, raid_attack_value / 5000.0), (171, 84, 64, 255))
        stat_bar(434, 394, 390, "Health", f"{total_health_value:,}", min(1.0, total_health_value / 20000.0), (112, 151, 93, 255))
        stat_bar(844, 394, 390, "Defense", f"{raid_defense_value:,}", min(1.0, raid_defense_value / 5000.0), (88, 118, 164, 255))

        amulet_text = "None"
        if amulet_data:
            amulet_tier = self._safe_int(amulet_data.get("tier"), 0)
            raw_amulet_type = str(amulet_data.get("type") or "").strip().lower()
            amulet_type_map = {
                "health": "HP",
                "defense": "Def",
                "attack": "Attack",
                "balanced": "Balanced",
            }
            amulet_type_label = amulet_type_map.get(raw_amulet_type, raw_amulet_type.capitalize() or "Unknown")
            amulet_text = f"Tier {amulet_tier} {amulet_type_label}"

        ledger = [
            ("Money", f"${self._compact_number(money)}"),
            ("Guild", guild_name or "None"),
            ("God", god_name),
            ("Raid ATK", f"{raid_attack_value:,}"),
            ("Raid DEF", f"{raid_defense_value:,}"),
            ("Amulet", amulet_text),
            ("Health", f"{total_health_value:,}"),
            ("PvP Wins", f"{pvp_wins:,}"),
            ("Pet", pet_name or "None"),
            ("Marriage", marriage_name or "None"),
        ]
        max_value = ledger_rect[2] - ledger_rect[0] - 224
        y = 546
        for k, v in ledger:
            draw.text((ledger_rect[0] + 18, y), f"{k}:", font=label_font, fill=colors["muted"])
            draw.text((ledger_rect[0] + 210, y), clip(v, value_font, max_value), font=value_font, fill=colors["text"])
            y += 33

        px1, py1, px2, py2 = pet_rect
        pet_w = px2 - px1 - 28

        async def fetch_remote_image(url: str) -> Optional[Image.Image]:
            if not url:
                return None
            try:
                async with self.bot.trusted_session.get(url) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.read()
                return Image.open(BytesIO(data)).convert("RGBA")
            except Exception:
                return None

        def trust_tier(value: int) -> tuple[str, int]:
            if value >= 81:
                return "Devoted", 10
            if value >= 61:
                return "Loyal", 8
            if value >= 41:
                return "Trusting", 5
            if value >= 21:
                return "Cautious", 0
            return "Distrustful", -10

        def pet_bar(y_pos: int, label: str, value: int, color: tuple[int, int, int, int]) -> int:
            clamped = max(0, min(100, int(value)))
            draw.text(
                (px1 + 14, y_pos),
                clip(f"{label} {clamped}%", micro_font, pet_w),
                font=micro_font,
                fill=colors["muted"],
            )
            bar_y = y_pos + 22
            draw.rounded_rectangle(
                (px1 + 14, bar_y, px2 - 14, bar_y + 14),
                radius=6,
                fill=colors["bar_bg"],
                outline=colors["border_dim"],
                width=1,
            )
            fill_w = int(((px2 - px1 - 30) * clamped) / 100)
            if fill_w > 0:
                draw.rounded_rectangle(
                    (px1 + 15, bar_y + 1, px1 + 15 + fill_w, bar_y + 13),
                    radius=5,
                    fill=color,
                )
            return bar_y + 18

        def pet_combat_bar(
            y_pos: int,
            label: str,
            value: int,
            cap: int,
            color: tuple[int, int, int, int],
        ) -> int:
            safe_cap = max(1, cap)
            clamped = max(0, int(value))
            draw.text(
                (px1 + 20, y_pos),
                clip(f"{label} {clamped:,}", micro_font, pet_w - 12),
                font=micro_font,
                fill=colors["muted"],
            )
            bar_y = y_pos + 22
            draw.rounded_rectangle(
                (px1 + 20, bar_y, px2 - 20, bar_y + 16),
                radius=6,
                fill=colors["bar_bg"],
                outline=colors["border_dim"],
                width=1,
            )
            fill_w = int(((px2 - px1 - 42) * min(1.0, clamped / safe_cap)))
            if fill_w > 0:
                draw.rounded_rectangle(
                    (px1 + 21, bar_y + 1, px1 + 21 + fill_w, bar_y + 15),
                    radius=5,
                    fill=color,
                )
            return bar_y + 16

        portrait_size = min(max(210, pet_w - 24), 320)
        portrait_x = px1 + ((px2 - px1) - portrait_size) // 2
        portrait_y = py1 + 78
        draw.rounded_rectangle(
            (portrait_x - 10, portrait_y - 10, portrait_x + portrait_size + 10, portrait_y + portrait_size + 10),
            radius=18,
            fill=((63, 41, 25, 235) if theme.classic else theme.background),
            outline=colors["border_dim"],
            width=2,
        )

        if pet_data:
            pet_display_name = str(
                pet_data.get("name") or pet_data.get("default_name") or pet_name or "Unknown"
            )
            pet_level = max(1, min(100, self._safe_int(pet_data.get("level"), 1)))
            pet_stage = str(pet_data.get("growth_stage") or "Unknown").capitalize()
            pet_element_key = str(pet_data.get("element") or "").strip().lower()
            pet_element = "Nature" if pet_element_key == "earth" else (pet_element_key.capitalize() if pet_element_key else "Unknown")
            pet_happiness = max(0, min(100, self._safe_int(pet_data.get("happiness"), 0)))
            pet_hunger = max(0, min(100, self._safe_int(pet_data.get("hunger"), 0)))
            pet_trust = max(0, min(100, self._safe_int(pet_data.get("trust_level"), 0)))
            pet_hp_base = self._safe_float(pet_data.get("hp"), 0.0)
            pet_attack_base = self._safe_float(pet_data.get("attack"), 0.0)
            pet_defense_base = self._safe_float(pet_data.get("defense"), 0.0)
            pet_iv = self._safe_int(pet_data.get("IV"), 0)
            trust_name, trust_bonus = trust_tier(pet_trust)
            level_multiplier = 1 + (pet_level * 0.01)
            trust_multiplier = 1 + (trust_bonus / 100.0)
            pet_hp = max(0, int(round(pet_hp_base * level_multiplier * trust_multiplier)))
            pet_attack = max(0, int(round(pet_attack_base * level_multiplier * trust_multiplier)))
            pet_defense = max(0, int(round(pet_defense_base * level_multiplier * trust_multiplier)))

            pet_img = await fetch_remote_image(str(pet_data.get("url") or ""))
            if pet_img:
                pet_img = ImageOps.fit(pet_img, (portrait_size, portrait_size), method=resample)
                rounded_mask = Image.new("L", (portrait_size, portrait_size), 0)
                ImageDraw.Draw(rounded_mask).rounded_rectangle(
                    (0, 0, portrait_size - 1, portrait_size - 1), radius=14, fill=255
                )
                src_alpha = pet_img.split()[3]
                combined_alpha = ImageChops.multiply(src_alpha, rounded_mask)
                pet_img.putalpha(combined_alpha)
                canvas.paste(pet_img, (portrait_x, portrait_y), pet_img)
            else:
                draw.rounded_rectangle(
                    (portrait_x, portrait_y, portrait_x + portrait_size, portrait_y + portrait_size),
                    radius=14,
                    fill=((82, 59, 38, 240) if theme.classic else theme.background),
                    outline=colors["border_dim"],
                    width=1,
                )
                draw.text(
                    (portrait_x + 24, portrait_y + portrait_size // 2 - 16),
                    "No Pet Image",
                    font=tiny_font,
                    fill=colors["muted"],
                )

            y_cursor = portrait_y + portrait_size + 20
            draw.text(
                (px1 + 14, y_cursor),
                clip(pet_display_name, tiny_font, pet_w),
                font=tiny_font,
                fill=colors["text"],
            )
            y_cursor += 34
            draw.text(
                (px1 + 14, y_cursor),
                clip(f"Lv {pet_level} | {pet_element}", micro_font, pet_w),
                font=micro_font,
                fill=colors["muted"],
            )
            y_cursor += 26
            draw.text(
                (px1 + 14, y_cursor),
                clip(f"Stage: {pet_stage}", micro_font, pet_w),
                font=micro_font,
                fill=colors["muted"],
            )
            y_cursor += 26
            draw.text(
                (px1 + 14, y_cursor),
                clip(f"Bond: {trust_name} ({trust_bonus:+d}%)", micro_font, pet_w),
                font=micro_font,
                fill=colors["muted"],
            )
            y_cursor += 32

            y_cursor = pet_bar(y_cursor, "Happy", pet_happiness, (112, 151, 93, 255))
            y_cursor = pet_bar(y_cursor, "Hunger", pet_hunger, (171, 84, 64, 255))
            y_cursor = pet_bar(y_cursor, "Trust", pet_trust, (88, 118, 164, 255))

            combat_top = max(y_cursor + 12, py2 - 248)
            draw.rounded_rectangle(
                (px1 + 12, combat_top, px2 - 12, py2 - 18),
                radius=14,
                fill=((76, 53, 32, 220) if theme.classic else theme.background),
                outline=colors["border_dim"],
                width=2,
            )
            draw.text(
                (px1 + 20, combat_top + 10),
                clip(f"Combat Readout | IV {pet_iv}%", micro_font, pet_w - 10),
                font=micro_font,
                fill=colors["border"],
            )
            combat_y = combat_top + 40
            combat_y = pet_combat_bar(combat_y, "HP", pet_hp, 30000, (112, 151, 93, 255))
            combat_y = pet_combat_bar(combat_y + 4, "ATK", pet_attack, 6000, (171, 84, 64, 255))
            pet_combat_bar(combat_y + 4, "DEF", pet_defense, 6000, (88, 118, 164, 255))
        else:
            draw.rounded_rectangle(
                (portrait_x, portrait_y, portrait_x + portrait_size, portrait_y + portrait_size),
                radius=14,
                fill=((82, 59, 38, 240) if theme.classic else theme.background),
                outline=colors["border_dim"],
                width=1,
            )
            draw.text(
                (portrait_x + 24, portrait_y + portrait_size // 2 - 16),
                "No Pet Equipped",
                font=tiny_font,
                fill=colors["muted"],
            )
            draw.text(
                (px1 + 14, portrait_y + portrait_size + 24),
                "Use $pets equip",
                font=micro_font,
                fill=colors["muted"],
            )

        def item_type_name(item) -> str:
            if not item:
                return ""
            return str(item.get("type") or item.get("type_") or "").strip().title()

        def combo_stance(right_item, left_item) -> str:
            r_type = item_type_name(right_item)
            l_type = item_type_name(left_item)
            types = [t for t in (r_type, l_type) if t]

            if not types:
                return "Traveler's Poise"

            if len(types) == 2 and r_type == l_type:
                twin_map = {
                    "Bow": "Eagle Volley",
                    "Scythe": "Reaper's Arc",
                    "Mace": "Titan Maul",
                    "Shield": "Twin Aegis",
                    "Sword": "Twinblade Dance",
                    "Dagger": "Twin Fang",
                    "Knife": "Twin Fang",
                    "Wand": "Twin Sigils",
                    "Axe": "Blood Reavers",
                    "Hammer": "Stonebreak Pair",
                    "Spear": "Dual Pike Drill",
                }
                return twin_map.get(r_type, f"Twin {r_type} Form")

            # One shield + one weapon
            if "Shield" in types and any(t != "Shield" for t in types):
                weapon = next((t for t in types if t != "Shield"), "")
                shield_map = {
                    "Sword": "Guardian Knight",
                    "Axe": "Bulwark Reaver",
                    "Hammer": "Citadel Breaker",
                    "Wand": "Arcane Bastion",
                    "Spear": "Phalanx Pike",
                    "Dagger": "Viper Bulwark",
                    "Knife": "Viper Bulwark",
                    "Bow": "Aegis Archer",
                    "Scythe": "Gravewarden",
                    "Mace": "Sanctified Bastion",
                }
                return shield_map.get(weapon, "Aegis Stance")

            # Dual wield non-shields
            if len(types) == 2 and all(t != "Shield" for t in types):
                pair = tuple(sorted(types))
                dual_map = {
                    ("Dagger", "Knife"): "Shadow Fang",
                    ("Axe", "Hammer"): "Ravager Pair",
                    ("Dagger", "Sword"): "Duelist's Dance",
                    ("Knife", "Sword"): "Duelist's Dance",
                    ("Dagger", "Wand"): "Spellblade Tempo",
                    ("Knife", "Wand"): "Spellblade Tempo",
                    ("Spear", "Sword"): "Dragoon Cross",
                }
                return dual_map.get(pair, "Twinblade Tempo")

            # Single weapon
            single = types[0]
            single_map = {
                "Bow": "Ranger's Focus",
                "Wand": "Arcanist Focus",
                "Spear": "Lancer Reach",
                "Dagger": "Assassin Veil",
                "Knife": "Assassin Veil",
                "Sword": "Duelist Guard",
                "Axe": "Berserker Rush",
                "Hammer": "Warden Crush",
                "Scythe": "Reaper's Poise",
                "Mace": "Crusader Weight",
                "Shield": "Fortress Stance",
            }
            return single_map.get(single, "Balanced Form")

        stance = combo_stance(right_hand, left_hand)
        draw.text(
            (gear_rect[0] + 20, 548),
            clip(f"Battle Stance: {stance}", tiny_font, gear_rect[2] - gear_rect[0] - 40),
            font=tiny_font,
            fill=colors["muted"],
        )

        gear_x = gear_rect[0] + 16
        gear_w = gear_rect[2] - gear_rect[0] - 32

        def item_block(x, y, width_px, title, item):
            draw.rounded_rectangle((x, y, x + width_px, y + 108), radius=14, fill=((76, 53, 32, 220) if theme.classic else theme.background), outline=colors["border_dim"], width=2)
            draw.text((x + 14, y + 10), title, font=label_font, fill=colors["border"])
            if item:
                name = clip(str(item.get("name", "Unknown")), value_font, max(120, width_px - 28))
                kind = clip(str(item.get("type", "Unknown")), tiny_font, max(80, width_px - 170))
                power_val = self._format_stat_value(self._effective_item_primary_stat(item))
                draw.text((x + 14, y + 44), name, font=value_font, fill=colors["text"])
                draw.text((x + 14, y + 76), f"{kind} | Power {power_val}", font=tiny_font, fill=colors["muted"])
            else:
                draw.text((x + 14, y + 52), "None Equipped", font=value_font, fill=colors["muted"])

        item_block(gear_x, 580, gear_w, "Right Hand", right_hand)
        item_block(gear_x, 708, gear_w, "Left Hand", left_hand)

        mission_text = "No active mission"
        if mission:
            mission_name = ADVENTURE_NAMES.get(mission[0], str(mission[0]))
            mission_text = mission_name
        draw.rounded_rectangle((gear_x, 830, gear_x + gear_w, 876), radius=12, fill=((76, 53, 32, 230) if theme.classic else theme.background), outline=colors["border_dim"], width=2)
        draw.text((gear_x + 16, 839), "Quest:", font=label_font, fill=colors["border"])
        draw.text((gear_x + 118, 843), clip(mission_text, tiny_font, max(80, gear_w - 132)), font=tiny_font, fill=colors["text"])

        #footer = "Fable Reborn - Dragon Chronicle" if theme.classic else f"Fable Reborn / {theme.name}"
        #draw.text((width - 16 - tw(footer, tiny_font), height - (19 if theme.classic else 25)), footer, font=tiny_font, fill=colors["muted"])

        output = BytesIO()
        if theme.rarity in ("Transcendent", "Fable") or theme.layout == "wishlight":
            # Pass the already resolved gameplay values to a separate visual format.
            # The folio never reads stats back from pixels or recalculates combat.
            companion = None
            if pet_data:
                companion = dict(
                    name=pet_display_name, level=pet_level, element=pet_element,
                    stage=pet_stage, bond=f"{trust_name} ({trust_bonus:+d}%)", iv=pet_iv,
                    happiness=pet_happiness, hunger=pet_hunger, trust=pet_trust,
                    hp=pet_hp, attack=pet_attack, defense=pet_defense, image=pet_img,
                )
            equipment = []
            for label, item in (("RIGHT HAND", right_hand), ("LEFT HAND", left_hand)):
                equipment.append(dict(
                    label=label, name=str(item.get("name") or "Unknown") if item else "None equipped",
                    detail=(f"{item_type_name(item)} / Power {self._format_stat_value(self._effective_item_primary_stat(item))}"
                            f" / {str(item.get('element') or 'No element').title()}") if item else "Empty slot",
                ))
            if theme.layout == "wishlight":
                folio = render_wishlight
            else:
                folio = render_fable if theme.rarity == "Fable" else render_transcendent
            canvas = folio(theme, dict(
                name=card_name, race=race_name, classes=classes, level=level, rarity=rarity,
                xp_progress=xp_progress, power=power, luck=luck_percent,
                attack=raid_attack_value, defense=raid_defense_value, health=total_health_value,
                avatar=avatar, user_id=user.id, rank_xp=rank_xp, rank_money=rank_money,
                badges=badge_lines, ascension=ascension_title, jury_title=jury_title,
                ledger=ledger, equipment=equipment, stance=stance, mission=mission_text,
                companion=companion, sprite=char_sprite if ingame_character_rendered else None,
                sprite_name=str(tiamat_player.get("display_name") or card_name) if ingame_character_rendered else "",
            ))
        elif not theme.classic:
            canvas = add_theme_banner(canvas, theme)
        # JPEG encodes in ~10ms where PNG took hundreds; subsampling=0 keeps full
        # colour so thin foil lines and small lettering stay crisp.
        canvas.convert("RGB").save(output, format="JPEG", quality=92, subsampling=0)
        output.seek(0)
        return output

    @classmethod
    def _preset_amulet_none_marker(cls) -> int:
        return -cls._PRESET_AMULET_MARKER_OFFSET

    @classmethod
    def _preset_amulet_id_to_marker(cls, amulet_id: int) -> int:
        return -(cls._PRESET_AMULET_MARKER_OFFSET + amulet_id)

    @classmethod
    def _is_preset_amulet_marker(cls, value: int) -> bool:
        return value <= cls._preset_amulet_none_marker()

    @classmethod
    def _preset_marker_to_amulet_id(cls, marker: int) -> Optional[int]:
        if marker == cls._preset_amulet_none_marker():
            return None
        if marker < cls._preset_amulet_none_marker():
            amulet_id = -marker - cls._PRESET_AMULET_MARKER_OFFSET
            if amulet_id > 0:
                return amulet_id
        return None

    @staticmethod
    def _preset_amulet_mode_enabled(mode: str) -> Optional[bool]:
        normalized = (mode or "items").strip().lower()
        if normalized in {"items", "item", "gear", "weapon", "weapons"}:
            return False
        if normalized in {"all", "amulet", "amulets", "full"}:
            return True
        return None

    def _split_preset_saved_ids(
        self, raw_ids: list[int] | tuple[int, ...] | None
    ) -> tuple[list[int], bool, Optional[int]]:
        item_ids: list[int] = []
        preset_has_amulet_state = False
        preset_amulet_id: Optional[int] = None

        for raw_id in raw_ids or []:
            if self._is_preset_amulet_marker(raw_id):
                preset_has_amulet_state = True
                parsed_amulet_id = self._preset_marker_to_amulet_id(raw_id)
                if parsed_amulet_id is not None:
                    preset_amulet_id = parsed_amulet_id
                continue
            item_ids.append(raw_id)

        return item_ids, preset_has_amulet_state, preset_amulet_id

    async def get_preset_limit(self, conn, user_id: int) -> int:
        """How many presets this user may keep, by donator tier."""
        tier = await conn.fetchval('SELECT tier FROM profile WHERE "user" = $1;', int(user_id)) or 0
        return self.PRESET_SLOTS_BY_TIER.get(int(tier), self.MAX_PRESETS)

    async def sanitize_presets_for_user(
        self,
        user_id: int,
        *,
        preset_id: str | None = None,
        conn=None,
    ) -> dict[str, list[str]]:
        local = conn is None
        if local:
            conn = await self.bot.pool.acquire()
        try:
            if preset_id is None:
                rows = await conn.fetch(
                    """
                    SELECT preset_id, item_ids, gear_ids
                    FROM presets
                    WHERE user_id = $1
                    ORDER BY preset_id;
                    """,
                    user_id,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT preset_id, item_ids, gear_ids
                    FROM presets
                    WHERE user_id = $1 AND preset_id = $2;
                    """,
                    user_id,
                    preset_id,
                )
            if not rows:
                return {"updated": [], "deleted": []}

            gear_ids: list[int] = []
            amulet_ids: list[int] = []
            for row in rows:
                row_item_ids, _, row_amulet_id = self._split_preset_saved_ids(
                    row["item_ids"]
                )
                gear_ids.extend(row_item_ids)
                if row_amulet_id is not None:
                    amulet_ids.append(row_amulet_id)

            valid_gear_ids = set()
            if gear_ids:
                valid_gear_rows = await conn.fetch(
                    """
                    SELECT id
                    FROM allitems
                    WHERE owner = $1 AND id = ANY($2::bigint[]);
                    """,
                    user_id,
                    list(dict.fromkeys(gear_ids)),
                )
                valid_gear_ids = {int(row["id"]) for row in valid_gear_rows}

            valid_amulet_ids = set()
            if amulet_ids:
                valid_amulet_rows = await conn.fetch(
                    """
                    SELECT id
                    FROM amulets
                    WHERE user_id = $1 AND id = ANY($2::bigint[]);
                    """,
                    user_id,
                    list(dict.fromkeys(amulet_ids)),
                )
                valid_amulet_ids = {int(row["id"]) for row in valid_amulet_rows}

            armor_ids = list(dict.fromkeys(
                int(armor_id) for row in rows for armor_id in (row["gear_ids"] or [])
            ))
            valid_armor_ids = None
            if armor_ids and await conn.fetchval("SELECT to_regclass('equipment_items') IS NOT NULL;"):
                valid_armor_rows = await conn.fetch(
                    """
                    SELECT id
                    FROM equipment_items
                    WHERE owner_id = $1 AND id = ANY($2::bigint[]);
                    """,
                    user_id,
                    armor_ids,
                )
                valid_armor_ids = {int(row["id"]) for row in valid_armor_rows}

            result = {"updated": [], "deleted": []}
            for row in rows:
                original_ids = list(row["item_ids"] or [])
                cleaned_ids: list[int] = []
                changed = False

                for raw_id in original_ids:
                    if self._is_preset_amulet_marker(raw_id):
                        amulet_marker_id = self._preset_marker_to_amulet_id(raw_id)
                        if amulet_marker_id is None or amulet_marker_id in valid_amulet_ids:
                            cleaned_ids.append(raw_id)
                        else:
                            changed = True
                        continue

                    if raw_id in valid_gear_ids:
                        cleaned_ids.append(raw_id)
                    else:
                        changed = True

                original_armor = [int(armor_id) for armor_id in (row["gear_ids"] or [])]
                cleaned_armor = original_armor
                if valid_armor_ids is not None:
                    cleaned_armor = [a for a in original_armor if a in valid_armor_ids]
                    if cleaned_armor != original_armor:
                        changed = True

                if not changed:
                    continue

                if cleaned_ids or cleaned_armor:
                    await conn.execute(
                        """
                        UPDATE presets
                        SET item_ids = $1, gear_ids = $4
                        WHERE user_id = $2 AND preset_id = $3;
                        """,
                        cleaned_ids,
                        user_id,
                        row["preset_id"],
                        cleaned_armor,
                    )
                    result["updated"].append(str(row["preset_id"]))
                else:
                    await conn.execute(
                        """
                        DELETE FROM presets
                        WHERE user_id = $1 AND preset_id = $2;
                        """,
                        user_id,
                        row["preset_id"],
                    )
                    result["deleted"].append(str(row["preset_id"]))

            return result
        finally:
            if local:
                await self.bot.pool.release(conn)

    @checks.has_no_char()
    @user_cooldown(3600)
    @commands.command(aliases=["new", "c", "start"], brief=_("Create a new character"))
    @locale_doc
    async def create(self, ctx, *, name: str = None):
        _(
            """`[name]` - The name to give your character; will be interactive if not given

            Create a new character and start playing FableRPG.

            (This command has a cooldown of 1 hour.)"""
        )

        from discord import Embed

        if not name:
            # Create an embed with a title and description
            embed = Embed(
                title="Character Creation",
                description=(
                    "What shall your character's name be? (Minimum 3 Characters, Maximum 20)\n\n"
                    "**Please note that with the creation of a character, you agree to these rules:**\n"
                    "1) Only up to two characters per individual\n"
                    "2) No abusing or benefiting from bugs or exploits\n"
                    "3) Be friendly and kind to other players\n"
                    "4) Trading in-game content for anything outside of the game is prohibited\n\n"
                    "FableRPG is a global bot, your characters are valid everywhere"
                ),
                color=0x00FF00  # You can customize the color of the embed here
            )

            # Send the embed message
            await ctx.send(embed=embed)



            # Send an additional message asking for the character's name
            name_msg = await ctx.send(_("Please reply with your character's name within 60 seconds."))

            def mycheck(amsg):
                return amsg.author == ctx.author and amsg.channel == ctx.channel

            try:
                name_response = await self.bot.wait_for("message", timeout=60, check=mycheck)
            except asyncio.TimeoutError:
                await ctx.send(_("Timeout expired. Please retry!"))
                await self.bot.reset_cooldown(ctx)
                return

            name = name_response.content
        else:
            if len(name) < 3 or len(name) > 20:
                await ctx.send(_("Character names must be at least 3 characters and up to 20."))
                await self.bot.reset_cooldown(ctx)
                return

        if "`" in name:
            await ctx.send(_("Illegal character (`) found in the name. Please try again and choose another name."))
            await self.bot.reset_cooldown(ctx)
            return

        # Check if user exists in the second database and offer migration if needed
        async with self.bot.second_pool.acquire() as conn:
            result = await conn.fetchrow('SELECT "money", "xp" FROM profile WHERE "user" = $1', ctx.author.id)

        if result:
            money = result['money']
            xp = result['xp']
            money = min(money, 300000)
            xp = min(xp, 5475604)

            from discord import Embed
            embed = Embed(
                title="Migration Details",
                description=(
                    "Here's what will and won't be migrated to your new character:"
                    "\n\n**Weapons:** Won't be migrated"
                    "\n**Raid Stats:** Won't be migrated"
                    "\n**Favor:** Won't be migrated"
                    "\n**XP:** Will be migrated (Up to level 30 cap)"
                    "\n**Money:** Will be migrated ($300,000 Max)"
                    "\n\nYou will only be given this option once."
                ),
                color=0x00ff00  # You can customize the color as needed
            )

            # Send the embed message
            await ctx.send(embed=embed)
            Level = int(rpgtools.xptolevel(xp))
            # Use ctx.confirm for migration confirmation
            if not await ctx.confirm(
                    _(
                        "It looks like you already have data in Idle's database. Do you want to migrate your XP and money to this new character?"
                        f"\n\nCharacter Level: **{Level}** with a small fortune of **${money}**."
                    )
            ):
                await ctx.send(_("Migration cancelled. Creating your new character without migration."))
                await self.create_character_without_migration(ctx, name)
            else:
                await self.migrate_and_create_character(ctx, name, xp, money)
        else:
            # Create the new character if no data exists in the second database
            await self.create_character_without_migration(ctx, name)

    async def create_character_without_migration(self, ctx, name):

        async with self.bot.pool.acquire() as primary_conn:
            async with primary_conn.transaction():
                await primary_conn.execute(
                    "INSERT INTO profile VALUES ($1, $2, $3, $4);",
                    ctx.author.id,
                    name,
                    100,
                    0,
                )
                await self.bot.create_item(
                    name=_("Starter Sword"),
                    value=0,
                    type_="Sword",
                    element="fire",
                    damage=3.0,
                    armor=0.0,
                    owner=ctx.author,
                    hand="any",
                    equipped=True,
                    conn=primary_conn,
                )
                await self.bot.create_item(
                    name=_("Starter Shield"),
                    value=0,
                    type_="Shield",
                    element="fire",
                    damage=0.0,
                    armor=3.0,
                    owner=ctx.author,
                    hand="left",
                    equipped=True,
                    conn=primary_conn,
                )
                await self.bot.log_transaction(
                    ctx,
                    from_=1,
                    to=ctx.author.id,
                    subject="Starting out",
                    data={"Gold": 100},
                    conn=primary_conn,
                )
                await primary_conn.execute(
                    'UPDATE profile SET "discordtag" = $1 WHERE "user" = $2',
                    str(ctx.author), ctx.author.id
                )

                async with self.bot.second_pool.acquire() as secondary_conn:
                    await secondary_conn.execute('DELETE FROM profile WHERE "user" = $1', ctx.author.id)

        await ctx.send(
            _(
                "Successfully created your new character **{name}**! Now use"
                " `{prefix}profile` to view your character!"
            ).format(name=name, prefix=ctx.clean_prefix)
        )

    async def migrate_and_create_character(self, ctx, name, xp, money):
        try:
            Level = int(rpgtools.xptolevel(xp))
            Statpoints = Level // 2
            # Convert user ID to integer if needed
            user_id = int(ctx.author.id)

            async with self.bot.pool.acquire() as primary_conn:
                async with primary_conn.transaction():
                    await primary_conn.execute(
                        'INSERT INTO profile ("user", name, xp, money, statpoints, resetpotion) VALUES ($1, $2, $3, $4, $5, $6);',
                        user_id,  # Integer
                        name,
                        xp,
                        money,
                        Statpoints,
                        1,
                    )
                    await self.bot.create_item(
                        name=_("Starter Sword"),
                        value=0,
                        type_="Sword",
                        element="fire",
                        damage=3.0,
                        armor=0.0,
                        owner=ctx.author,
                        hand="any",
                        equipped=True,
                        conn=primary_conn,
                    )
                    await self.bot.create_item(
                        name=_("Starter Shield"),
                        value=0,
                        type_="Shield",
                        element="fire",
                        damage=0.0,
                        armor=3.0,
                        owner=ctx.author,
                        hand="left",
                        equipped=True,
                        conn=primary_conn,
                    )
                    await self.bot.log_transaction(
                        ctx,
                        from_=1,
                        to=user_id,
                        subject="Starting out",
                        data={"Gold": 100},
                        conn=primary_conn,
                    )
                    await primary_conn.execute(
                        'UPDATE profile SET "discordtag" = $1 WHERE "user" = $2',
                        str(ctx.author),  # Integer
                        user_id
                    )

            # Delete data from the second database
            async with self.bot.second_pool.acquire() as secondary_conn:
                await secondary_conn.execute('DELETE FROM profile WHERE "user" = $1', user_id)

            await ctx.send(
                _(
                    "Successfully migrated your data and created your new character **{name}**! Now use"
                    " `{prefix}profile` to view your character!"
                ).format(name=name, prefix=ctx.clean_prefix)
            )
        except Exception as e:
            import traceback
            error_message = f"Error occurred: {e}\n"
            error_message += traceback.format_exc()
            await ctx.send("That item could not be used right now. Please try again shortly.")
            print(error_message)

    @is_gm()
    @commands.command(name="check_user", brief="Check if your ID exists in the second database")
    async def check_user(self, ctx):
        user_id = ctx.author.id

        # Acquire a connection from the second database pool
        async with self.bot.second_pool.acquire() as conn:
            # Check if the user's ID exists in the `profile` table
            result = await conn.fetchval('SELECT 1 FROM profile WHERE "user" = $1', user_id)

        if result:
            await ctx.send(f"Your ID `{user_id}` exists in the second database!")
        else:
            await ctx.send(f"Your ID `{user_id}` does not exist in the second database.")


    @checks.has_char()
    @commands.command(name="playersettings", aliases=["preferences", "prefs"])
    async def player_settings_command(self, ctx):
        """Open a central panel for profile, battle, PvE, and minigame preferences."""
        view = await PlayerSettingsView.create(ctx, self)
        view.message = await ctx.send(embed=view.build_embed(), view=view)

    @commands.command(name="profilepref")
    async def profilepref_command(self, ctx, preference: Optional[int] = None):
        if preference is None:
            command = self.bot.get_command("playersettings")
            return await ctx.invoke(command)
        if preference == 1:
            new_profilestyle = False
            new_profilestyleText = "the new format"
        elif preference == 2:
            new_profilestyle = True
            new_profilestyleText = "the old format"
        else:
            await ctx.send("Invalid preference value. Use `1` for the new style or `2` for the old style.")
            return

        # Update the profilestyle column in the database
        async with self.bot.pool.acquire() as conn:
            update_query = 'UPDATE profile SET profilestyle = $1 WHERE "user" = $2'
            await conn.execute(update_query, new_profilestyle, ctx.author.id)

        await ctx.send(f"Profile preference updated to {new_profilestyleText}")

    @commands.command(aliases=["me", "p"], brief=_("View someone's profile"))
    @locale_doc
    async def profile(self, ctx, *, person: str = None):
        _(
            """`[person]` - The person whose profile to view; defaults to oneself

            View someone's profile. This will send an image.`"""
        )


        try:
            if person is None:
                person = str(ctx.author.id)

            id_pattern = re.compile(r'^\d{17,19}$')
            mention_pattern = re.compile(r'<@!?(\d{17,19})>')
            match = mention_pattern.match(person)

            if match:
                person = int(match.group(1))
                person = await self.bot.fetch_user(int(person))

            elif id_pattern.match(person):
                person = await self.bot.fetch_user(int(person))
            else:
                # Try to fetch by discordtag from our database
                async with self.bot.pool.acquire() as conn:
                    query = 'SELECT "user" FROM profile WHERE discordtag = $1'
                    user_id = await conn.fetchval(query, person)
                person = await self.bot.fetch_user(int(user_id))

            targetid = person.id
            discordtag = "none"
            try:
                discordtag = person.display_name
            except Exception as e:
                pass

            async with self.bot.pool.acquire() as conn:
                # Fetch the profilestyle column for the given user by either discordtag or userid
                profilestyle_query = '''
                    SELECT profilestyle FROM profile 
                    WHERE "user" = $1 OR discordtag = $2
                '''
                profilestyle_result = await conn.fetchval(profilestyle_query, targetid, discordtag)

                # Convert the result to a boolean (assuming profilestyle is a boolean column)
                profilestyle = bool(profilestyle_result) if profilestyle_result is not None else False

            if not profilestyle:
                person = person or ctx.author
                targetid = person.id

                async with self.bot.pool.acquire() as conn:
                    profile = await conn.fetchrow(
                        'SELECT p.*, g.name AS guild_name FROM profile p LEFT JOIN guild g ON (g."id"=p."guild") WHERE "user"=$1;',
                        targetid,
                    )

                    if not profile:
                        return await ctx.send(
                            _("**{person}** does not have a character.").format(person=person)
                        )

                    items = await self.bot.get_equipped_items_for(targetid, conn=conn)
                    items = await self._apply_item_progression_to_items(
                        targetid,
                        items,
                        conn=conn,
                    )
                    mission = await self.bot.get_adventure(targetid)
                    synced_badges = await self._sync_auto_profile_badges(
                        user_id=targetid,
                        badges_raw=profile["badges"],
                        profile_xp=profile["xp"],
                        conn=conn,
                    )

                right_hand = None
                left_hand = None

                any_count = sum(1 for i in items if i["hand"] == "any")
                if len(items) == 2 and any_count == 1 and items[0]["hand"] == "any":
                    items = [items[1], items[0]]

                for i in items:
                    stat = f"{int(i['damage'] + i['armor'])}"
                    if i["hand"] == "both":
                        right_hand = left_hand = i
                    elif i["hand"] == "left":
                        left_hand = i
                    elif i["hand"] == "right":
                        right_hand = i
                    elif i["hand"] == "any":
                        if right_hand is None:
                            right_hand = i
                        else:
                            left_hand = i

                color = profile["colour"]
                color = [color["red"], color["green"], color["blue"], color["alpha"]]
                embed_color = discord.Colour.from_rgb(color[0], color[1], color[2])
                classes = [class_from_string(c) for c in profile["class"]]
                icons = okapi_class_icons(classes)

                guild_rank = None if not profile["guild"] else profile["guildrank"]

                marriage = (
                    await rpgtools.lookup(self.bot, profile["marriage"], return_none=True)
                    if profile["marriage"]
                    else None
                )

                if mission:
                    adventure_name = ADVENTURE_NAMES[mission[0]]
                    adventure_time = f"{mission[1]}" if not mission[2] else _("Finished")
                else:
                    adventure_name = None
                    adventure_time = None

                async with self.bot.pool.acquire() as conn:
                # Get custom positions for this user  
                    custom_positions_json = await conn.fetchval(
                        'SELECT custom_positions FROM profile WHERE "user" = $1',
                        targetid
                    )

                
                # Parse JSON string to dict before passing to get_positions_for_user
                custom_positions = json.loads(custom_positions_json) if custom_positions_json else None
                positions = ProfileCustomization.get_positions_for_user(custom_positions)
                scales = ProfileCustomization.get_scales_for_user(custom_positions)


                # A declared specialization replaces the class name at final evolution
                display_classes = profile["class"]
                spec_cog = self.bot.get_cog("Specializations")
                if spec_cog:
                    display_classes = await spec_cog.get_spec_display_classes(
                        targetid, profile["class"]
                    )

                # CASCADE: Prepare and debug the dictionary for Okapi JSON payload
                payload_for_okapi = {
                    "name": profile['name'],
                    "color": color,
                    "image": profile["background"],
                    "race": profile['race'],
                    "classes": display_classes,        # spec names at final evolution
                    "profession": "None",
                    "class_icons": icons,           # From user's snippet
                    "left_hand_item": self._profile_item_tuple(left_hand),
                    "right_hand_item": self._profile_item_tuple(right_hand),
                    "level": f"{rpgtools.xptolevel(profile['xp'])}",
                    "guild_rank": guild_rank,
                    "guild_name": profile["guild_name"], # From user's snippet
                    "money": f"{profile['money']}",
                    "pvp_wins": f"{profile['pvpwins']}", # From user's snippet
                    "marriage": marriage,               # From user's snippet
                    "god": profile["god"] or _("No God"),
                    "adventure_name": adventure_name,   # From user's snippet
                    "adventure_time": adventure_time,
                    "badges": [],
                    "positions": positions,
                    "scales": scales,
                }
                


                try:
                    bytebuffer = await render_profile_classic(
                        self.bot.trusted_session, payload_for_okapi
                    )
                except RenderError as e:
                    async with self.bot.pool.acquire() as conn:
                        # Update the background column in the profile table for the target user
                        update_query = 'UPDATE profile SET background = 0 WHERE "user" = $1'
                        await conn.execute(update_query, targetid)

                    return await ctx.send(
                        _(
                            "There was an error processing your image. Reason: {reason} ({detail}). (Due to this, the profile image has been reset)"
                        ).format(reason=e.reason, detail=e.detail)
                    )

                await ctx.send(
                    _("Your Profile:"),
                    file=discord.File(fp=io.BytesIO(bytebuffer), filename="image.png"),
                )
            else:
                person = person or ctx.author
                targetid = person.id

                async with self.bot.pool.acquire() as conn:
                    query = """
                        SELECT g.name
                        FROM profile p
                        JOIN guild g ON p.guild = g.ID
                        WHERE p.user = $1
                    """
                    db_guild_name = await conn.fetchval(query, targetid)
                    guild_name = str(db_guild_name) if db_guild_name is not None else None

                ret = await self.bot.pool.fetch(
                    "SELECT ai.*, i.equipped FROM profile p JOIN allitems ai ON"
                    " (p.user=ai.owner) JOIN inventory i ON (ai.id=i.item) WHERE"
                    ' p."user"=$1 AND ((ai."damage"+ai."armor" BETWEEN $2 AND $3) OR'
                    ' i."equipped") ORDER BY i."equipped" DESC, ai."damage"+ai."armor"'
                    " DESC;",
                    targetid,
                    0,
                    160,
                )
                ret = await self._apply_item_progression_to_items(targetid, ret)

                # Assuming you have 'name', 'damage', 'armor', and 'type' columns in 'allitems' table
                equipped_items = [row for row in ret if row['equipped']]

                # Separate variables for up to two equipped items
                item1 = equipped_items[0] if len(equipped_items) >= 1 else {"name": "None Equipped", "damage": 0,
                                                                            "armor": 0,
                                                                            "type": "None"}
                item2 = equipped_items[1] if len(equipped_items) >= 2 else {"name": "None Equipped", "damage": 0,
                                                                            "armor": 0,
                                                                            "type": "None"}

                async with self.bot.pool.acquire() as conn:
                    profile = await conn.fetchrow(
                        'SELECT p.*, g.name AS guild_name FROM profile p LEFT JOIN guild g ON (g."id"=p."guild") WHERE "user"=$1;',
                        targetid,
                    )

                    if not profile:
                        return await ctx.send(
                            _("**{person}** does not have a character.").format(person=person)
                        )

                    items = await self.bot.get_equipped_items_for(targetid, conn=conn)
                    items = await self._apply_item_progression_to_items(
                        targetid,
                        items,
                        conn=conn,
                    )
                    mission = await self.bot.get_adventure(targetid)
                    await self._sync_auto_profile_badges(
                        user_id=targetid,
                        badges_raw=profile["badges"],
                        profile_xp=profile["xp"],
                        conn=conn,
                    )

                # Apply race bonuses
                race = profile["race"].lower()  # Assuming the race is stored in lowercase in the database

                damage_total = (
                    self._effective_item_damage(item1)
                    + self._effective_item_damage(item2)
                )
                armor_total = (
                    self._effective_item_armor(item1)
                    + self._effective_item_armor(item2)
                )
                item1_name = item1["name"]
                item2_name = item2["name"]
                item1_type = item1["type"]
                item2_type = item2["type"]

                classes = [class_from_string(c) for c in profile["class"]]
                icons = [c.get_class_line_name().lower() if c else "none" for c in classes]

                # Assuming you have classes with specific weapon type bonuses
                classes = {
                    "raider": {"Axe": 5},
                    "mage": {"Wand": 5},
                    "warrior": {"Sword": 5},
                    "ranger": {"Bow": 10},
                    "reaper": {"Scythe": 10},
                    "penitent": {"Sword": 5},
                    "breathcaller": {"Wand": 5},
                    "paladin": {"Hammer": 5},
                    "thief": {"Knife": 5, "Dagger": 5},
                    "paragon": {"Spear": 5},
                    "tank": {"shield": 10}
                }



                # Initialize bonus
                class_bonus = 0

                # Check if the user has classes and apply the corresponding bonuses
                for class_name in icons:
                    class_info = classes.get(class_name.lower(), {})
                    for item in [item1_type, item2_type]:
                        item_bonus = class_info.get(item, 0)
                        class_bonus += item_bonus

                query_class = 'SELECT "class" FROM profile WHERE "user" = $1;'

                specified_words_values = {
                    "Novice": 1,
                    "Proficient": 2,
                    "Artisan": 3,
                    "Master": 4,
                    "Champion": 5,
                    "Vindicator": 6,
                    "Paragon": 7,
                }
                # Query data for ctx.author.id
                result_author = await self.bot.pool.fetch(query_class, ctx.author.id)
                if result_author:
                    author_classes = result_author[0]["class"]  # Assume it's a list of classes
                    for class_name in author_classes:
                        if class_name in specified_words_values:
                            class_bonus += specified_words_values[class_name]


                # Apply the class bonus to the damage total
                damage_total += class_bonus

                if race in ("human", "dragonkin"):
                    armor_total += 2
                    damage_total += 2
                elif race == "orc":
                    armor_total += 4
                elif race == "dwarf":
                    armor_total += 3
                    damage_total += 1
                elif race == "jikill":
                    damage_total += 4
                elif race == "elf":
                    armor_total += 1
                    damage_total += 3
                elif race == "elf":
                    armor_total += 1
                    damage_total -= 3
                elif race == "djinn":
                    armor_total -= 1
                    damage_total += 5
                elif race == "shadeborn":
                    armor_total += 5
                    damage_total -= 1

                right_hand = None
                left_hand = None


                async with self.bot.pool.acquire() as conn:
                    # Check if the user exists in the battletower table
                    level_query = "SELECT level FROM battletower WHERE id = $1"
                    level_result = await conn.fetchval(level_query, targetid)

                    # If the user doesn't exist, set the level to 0
                    level = level_result if level_result is not None else 0

                any_count = sum(1 for i in items if i["hand"] == "any")
                if len(items) == 2 and any_count == 1 and items[0]["hand"] == "any":
                    items = [items[1], items[0]]

                for i in items:
                    stat = f"{int(i['damage'] + i['armor'])}"
                    if i["hand"] == "both":
                        right_hand = left_hand = i
                    elif i["hand"] == "left":
                        left_hand = i
                    elif i["hand"] == "right":
                        right_hand = i
                    elif i["hand"] == "any":
                        if right_hand is None:
                            right_hand = i
                        else:
                            left_hand = i

                color = profile["colour"]
                color = [color["red"], color["green"], color["blue"], color["alpha"]]
                embed_color = discord.Colour.from_rgb(color[0], color[1], color[2])

                guild_rank = None if not profile["guild"] else profile["guildrank"]

                marriage = (
                    await rpgtools.lookup(self.bot, profile["marriage"], return_none=True)
                    if profile["marriage"]
                    else None
                )

                if mission:
                    adventure_name = ADVENTURE_NAMES[mission[0]]
                    adventure_time = f"{mission[1]}" if not mission[2] else _("Finished")
                else:
                    adventure_name = None
                    adventure_time = None

                # Prepare class names and icon names as lists of strings
                processed_classes = []
                if profile['class']:
                    for c_raw in profile['class']:
                        cls_obj = class_from_string(c_raw) # Assumes class_from_string exists and works
                        if cls_obj:
                            processed_classes.append(cls_obj)
                
                classes_str_list = [c.get_class_line_name() for c in processed_classes if c] if processed_classes else []
                class_icons_list = [c.get_class_line_name().lower() for c in processed_classes if c] if processed_classes else [] # Assuming icon is lowercase class name



                image_bytes = await render_profile_v2(
                    self.bot.trusted_session,
                    {
                        "name": profile['name'],
                        "color": color,
                        "image": profile["background"],
                        "race": profile['race'],
                        "classes": classes_str_list,
                        "profession": "None",
                        "damage": self._format_stat_value(damage_total),
                        "defense": self._format_stat_value(armor_total),
                        "swordName": f"{item1_name}",
                        "shieldName": f"{item2_name}",
                        "level": f"{rpgtools.xptolevel(profile['xp'])}",
                        "guild_rank": guild_rank,
                        "guild": guild_name,
                        "money": profile['money'],
                        "pvpWins": f"{profile['pvpwins']}",
                        "marriage": marriage if marriage else _("None"),
                        "god": profile["god"] or _("No God"),
                        "adventure": adventure_name or _("No Mission"),
                        "adventure_time": adventure_time,
                        "icons": class_icons_list,
                        "BT": f"{level}"
                    },
                )
                await ctx.send(file=discord.File(fp=BytesIO(image_bytes), filename="Profile.png"))
        except Exception as e:
            import traceback
            error_message = f"Error occurred: {e}\n"
            error_message += traceback.format_exc()
            await ctx.send(f"An error occurred during the render. {e}")
            print(error_message)  # Log for debugging

    @user_cooldown(300)
    @commands.command(aliases=["drink"], brief=_("Consume a potion or candy"))
    @locale_doc
    async def consume(self, ctx, item_type: str, target_arg: str = None, *, extra: str = None):
        """
        Consume either a reset potion, candy, or premium consumable.
        Valid types: ascension, reset, candy, highcandy, petage <pet_id>, petspeed <pet_id>, petxp <pet_id>, petmindwipe, petelement <pet_id> <element>, weapelement <weapon_id> <element>, tradein [theme]
        """
        try:
            item_type = item_type.lower()
            if is_contract_alias(item_type):
                # The contract has its own confirmation and is only spent on a real trade.
                await self.bot.reset_cooldown(ctx)
                return await start_trade_in(ctx, " ".join(filter(None, (target_arg, extra))) or None)
            if item_type in {"ascension", "ascention", "ascensionpotion", "ascension reset potion"}:
                if not await ctx.confirm("Consume **1 Ascension Reset Potion** to clear your mantle and choose again?"):
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send("Ascension reset cancelled. Your potion was kept.")
                success, message = await consume_ascension_potion(self.bot, ctx.author.id)
                if success:
                    message += f" Use `{ctx.clean_prefix}ascension` to choose your new mantle."
                else:
                    await self.bot.reset_cooldown(ctx)
                return await ctx.send(message)
            target_value = str(target_arg).strip() if target_arg is not None else None

            def parse_single_numeric_target():
                if not target_value:
                    return None
                return int(target_value) if target_value.isdigit() else None

            async with self.bot.pool.acquire() as conn:
                profile_query = """
                        SELECT resetpotion, levelcandy, highqualitylevelcandy, xp
                        FROM profile
                        WHERE "user" = $1;
                        """
                profile = await conn.fetchrow(profile_query, ctx.author.id)

            if not profile:
                await ctx.send("Error: Unable to retrieve profile data.")
                await self.bot.reset_cooldown(ctx)
                return

            if item_type == "reset":
                if profile['resetpotion'] < 1:
                    await ctx.send("You don't have enough reset potions.")
                    await self.bot.reset_cooldown(ctx)
                    return

                if not await ctx.confirm(
                        _(
                            f"You are about to consume a `{item_type} potion`. Proceed?"
                        ).format(
                            item_type=item_type
                        )
                ):
                    await ctx.send(_("Potion consumption cancelled."))
                    return await self.bot.reset_cooldown(ctx)

                async with self.bot.pool.acquire() as conn:
                    query = """
                            SELECT statpoints, statatk, statdef, stathp, resetpotion
                            FROM profile
                            WHERE "user" = $1
                            FOR UPDATE;
                            """
                    profile = await conn.fetchrow(query, ctx.author.id)

                if not profile:
                    return await ctx.send("Profile not found.")

                total_stats = profile["statpoints"] + profile["statatk"] + profile["statdef"] + profile["stathp"]

                async with self.bot.pool.acquire() as conn:
                    update_query = """
                            UPDATE profile
                            SET statatk = 0, statdef = 0, stathp = 0, statpoints = $1, resetpotion = resetpotion - 1
                            WHERE "user" = $2;
                            """
                    await conn.execute(update_query, total_stats, ctx.author.id)

                await ctx.send(
                    "Stats updated successfully. As you drink the reset potion, a wave of dizziness "
                    "washes over you, making the world spin for a moment. You feel disoriented but also strangely invigorated, "
                    "as if your very being has been refreshed."
                )

            elif item_type == "candy":
                if profile['levelcandy'] < 1:
                    await ctx.send("You don't have enough level candy.")
                    await self.bot.reset_cooldown(ctx)
                    return

                if not await ctx.confirm(_(f"You are about to consume a level candy. Proceed?")):
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(_("Candy consumption cancelled."))

                current_level = rpgtools.xptolevel(profile['xp'])
                current_xp = profile['xp']
                async with self.bot.pool.acquire() as conn:
                    # Consume the candy
                    await conn.execute(
                        'UPDATE profile SET levelcandy = levelcandy - 1 WHERE "user" = $1;',
                        ctx.author.id
                    )

                    xp = int(rpgtools.xptonextlevel(current_xp))

                    # Regular candy always gives one level
                    await conn.execute(
                        'UPDATE profile SET "xp" = "xp" + $1 WHERE "user" = $2;',
                        xp,
                        ctx.author.id
                    )
                    await self.bot.log_xp_watch_event(
                        ctx=ctx,
                        user_id=ctx.author.id,
                        delta=int(xp),
                        source="profile.consume.level_candy",
                        details={"item": "levelcandy"},
                        before_xp=current_xp,
                        after_xp=current_xp + xp,
                        conn=conn,
                    )
                    await self.bot.process_levelup(ctx, current_level + 1, current_level)

                await ctx.send(
                    f"You gained one level! As you eat the level candy, you feel a surge of energy course through your body, "
                    f"making you stronger and more experienced."
                )

            elif item_type == "highcandy":
                if profile['highqualitylevelcandy'] < 1:
                    await ctx.send("You don't have enough high quality level candy.")
                    await self.bot.reset_cooldown(ctx)
                    return

                if not await ctx.confirm(_(f"You are about to consume a high quality level candy. Proceed?")):
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(_("Candy consumption cancelled."))

                current_level = rpgtools.xptolevel(profile['xp'])
                current_xp = profile['xp']
                async with self.bot.pool.acquire() as conn:
                    # Consume the candy
                    await conn.execute(
                        'UPDATE profile SET highqualitylevelcandy = highqualitylevelcandy - 1 WHERE "user" = $1;',
                        ctx.author.id
                    )

                    # First level up
                    xp = int(rpgtools.xptonextlevel(current_xp))
                    await conn.execute(
                        'UPDATE profile SET "xp" = "xp" + $1 WHERE "user" = $2;',
                        xp,
                        ctx.author.id
                    )
                    await self.bot.log_xp_watch_event(
                        ctx=ctx,
                        user_id=ctx.author.id,
                        delta=int(xp),
                        source="profile.consume.highquality_level_candy",
                        details={"item": "highqualitylevelcandy", "step": 1},
                        before_xp=current_xp,
                        after_xp=current_xp + xp,
                        conn=conn,
                    )
                    await self.bot.process_levelup(ctx, current_level + 1, current_level)

                    # Second level up
                    new_xp = await conn.fetchval('SELECT xp FROM profile WHERE "user" = $1;', ctx.author.id)
                    newxp = int(rpgtools.xptonextlevel(new_xp))
                    await conn.execute(
                        'UPDATE profile SET "xp" = "xp" + $1 WHERE "user" = $2;',
                        newxp,
                        ctx.author.id
                    )
                    await self.bot.log_xp_watch_event(
                        ctx=ctx,
                        user_id=ctx.author.id,
                        delta=int(newxp),
                        source="profile.consume.highquality_level_candy",
                        details={"item": "highqualitylevelcandy", "step": 2},
                        before_xp=new_xp,
                        after_xp=new_xp + newxp,
                        conn=conn,
                    )
                    await self.bot.process_levelup(ctx, current_level + 2, current_level + 1)

                await ctx.send(
                    f"You gained two levels! As you eat the high quality level candy, you feel an intense surge of energy course through your body, "
                    f"making you much stronger and more experienced."
                )

            elif item_type in ["petage", "pet age potion"]:
                # Handle pet age potion consumption
                target_id = parse_single_numeric_target()
                if target_id is None:
                    await ctx.send("Please provide a pet ID: `$consume petage <pet_id>` or `$consume \"pet age potion\" <pet_id>`")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                success, message = await premium_cog.consume_pet_age_potion(ctx, target_id)
                if success:
                    await ctx.send(message)
                else:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return
                
            elif item_type in ["petspeed", "pet speed growth potion"]:
                # Handle pet speed growth potion consumption
                target_id = parse_single_numeric_target()
                if target_id is None:
                    await ctx.send("Please provide a pet ID: `$consume petspeed <pet_id>` or `$consume \"pet speed growth potion\" <pet_id>`")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                success, message = await premium_cog.consume_pet_speed_growth_potion(ctx, target_id)
                if success:
                    await ctx.send(message)
                else:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return
                
            elif item_type in ["petxp", "pet xp potion"]:
                # Handle pet XP potion consumption
                target_id = parse_single_numeric_target()
                if target_id is None:
                    await ctx.send("Please provide a pet ID: `$consume petxp <pet_id>` or `$consume \"pet xp potion\" <pet_id>`")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return
                
                success, message = await premium_cog.consume_pet_xp_potion(ctx, target_id)
                if success:
                    await ctx.send(message)
                else:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return

            elif item_type in ["petmindwipe", "pet mind wipe", "mindwipe"]:
                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return

                success, message = await premium_cog.consume_pet_mind_wipe(ctx)
                if not success:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return

            elif item_type in ["petelement", "pet element scroll", "pet element change", "petelementscroll"]:
                target_id = parse_single_numeric_target()
                if target_id is None or not extra:
                    await ctx.send(
                        "Please provide a pet ID and new element: "
                        "`$consume petelement <pet_id> <element>` or "
                        "`$consume \"pet element scroll\" <pet_id> <element>`"
                    )
                    await self.bot.reset_cooldown(ctx)
                    return

                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return

                success, message = await premium_cog.consume_pet_element_scroll(
                    ctx,
                    target_id,
                    extra.strip(),
                )
                if success:
                    await ctx.send(message)
                else:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return

            elif item_type in ["weapelement", "weapon element scroll", "elementscroll"]:
                # Handle weapon element scroll consumption
                target_id = parse_single_numeric_target()
                if target_id is None or not extra:
                    await ctx.send(
                        "Please provide a weapon ID and element: "
                        "`$consume weapelement <weapon_id> <element>` or "
                        "`$consume \"weapon element scroll\" <weapon_id> <element>`"
                    )
                    await self.bot.reset_cooldown(ctx)
                    return

                premium_cog = self.bot.get_cog("PremiumShop")
                if not premium_cog:
                    await ctx.send("Premium shop cog not found.")
                    await self.bot.reset_cooldown(ctx)
                    return

                success, message = await premium_cog.consume_weapon_element_scroll(
                    ctx,
                    target_id,
                    extra.strip(),
                )
                if success:
                    await ctx.send(message)
                else:
                    await ctx.send(f"Error: {message}")
                    await self.bot.reset_cooldown(ctx)
                return
                
            else:
                await ctx.send(
                    "Unknown item type. Valid types are: ascension, reset, candy, highcandy, "
                    "petage <pet_id>, petspeed <pet_id>, petxp <pet_id>, "
                    "petmindwipe, petelement <pet_id> <element>, "
                    "weapelement <weapon_id> <element>, tradein [theme]"
                )
                await self.bot.reset_cooldown(ctx)
                return

        except Exception as e:
            import traceback
            error_message = f"Error occurred: {e}\n"
            error_message += traceback.format_exc()
            await ctx.send(error_message)
            print(error_message)

    @commands.command(
        aliases=["p2", "pp"], brief=_("View someone's profile differently")
    )
    @locale_doc
    async def profile2(self, ctx, *, target: str = None):
        """
        [target] - The person whose profile to view

        View someone's profile. This will send an embed rather than an image and is usually faster.
        """
        # Resolve the target user by mention, user ID, or discordtag.
        try:
            # If no target is provided, default to the command author.
            if not target:
                target = str(ctx.author.id)
            else:
                # Only take the first space-separated part
                target = target.split()[0]

            id_pattern = re.compile(r"^\d{17,19}$")
            mention_pattern = re.compile(r"<@!?(\d{17,19})>")
            user = None

            # Check for a proper mention
            mention_match = mention_pattern.match(target)
            if mention_match:
                user_id = int(mention_match.group(1))
                user = await self.bot.fetch_user(user_id)
            # Check for a valid numeric ID
            elif id_pattern.match(target):
                user = await self.bot.fetch_user(int(target))
            else:
                # Try to fetch by discordtag from our database
                async with self.bot.pool.acquire() as conn:
                    query = 'SELECT "user" FROM profile WHERE discordtag = $1'
                    user_id = await conn.fetchval(query, target)
                if user_id:
                    user = await self.bot.fetch_user(int(user_id))
                else:
                    raise ValueError("User not found")

            target_user = user
            display_tag = target_user.display_name
        except Exception as e:
            await ctx.send(_("Unknown User"))
            return

        # Get extra data (ranks, equipment, profile, etc.)
        rank_money, rank_xp = await self.bot.get_ranks_for(target_user)
        items = await self.bot.get_equipped_items_for(target_user)
        items = await self._apply_item_progression_to_items(target_user.id, items)

        async with self.bot.pool.acquire() as conn:
            p_data = await conn.fetchrow(
                '''
                SELECT * FROM profile 
                WHERE "user" = $1 OR discordtag = $2
                ''',
                target_user.id,
                display_tag,
            )
            if not p_data:
                return await ctx.send(
                    _("**{target}** does not have a character.").format(target=target_user)
                )
            ascension_record = await conn.fetchrow(
                f'SELECT mantle, enabled FROM {ASCENSION_TABLE_NAME} WHERE user_id = $1;',
                target_user.id,
            )
            jury_title_unlocked = await conn.fetchval(
                'SELECT shop_title_unlocked FROM jurytower WHERE id = $1;',
                target_user.id,
            )
            mission = await self.bot.get_adventure(target_user)
            guild = await conn.fetchval('SELECT name FROM guild WHERE "id"=$1;', p_data["guild"])
            pet = await conn.fetchval(
                'SELECT default_name FROM monster_pets WHERE "user_id"=$1 AND equipped = true;',
                target_user.id,
            ) or "None"
        if pet != "None":
            pet = get_pet_display_name(self.bot, pet)
        ascension = get_ascension_mantle(None if ascension_record is None else ascension_record["mantle"])
        ascension_enabled = True if ascension_record is None else bool(ascension_record["enabled"])
        if ascension:
            ascension_title = f"{ascension.title} ({'Active' if ascension_enabled else 'Dormant'})"
        else:
            ascension_title = "Unclaimed"
        jury_title = JURY_COSMETIC_TITLE if jury_title_unlocked else None
        court_title_line = f"**Court Title:** {jury_title}\n" if jury_title else ""

        # Get color from profile data (use default color if not available)
        try:
            col_data = p_data.get("colour")
            colour = discord.Colour.from_rgb(col_data["red"], col_data["green"], col_data["blue"])
        except (KeyError, ValueError, TypeError):
            colour = discord.Colour.default()

        # Prepare mission time-left text if mission data exists.
        timeleft = "N/A"
        if mission:
            # mission[1] is a timedelta/duration, and mission[2] is a finished flag
            timeleft = str(mission[1]).split(".")[0] if not mission[2] else "Finished"

        # Determine equipped items for each hand.
        right_hand, left_hand = None, None
        # A quick adjustment if only one "any" exists in a pair of items.
        any_count = sum(1 for item in items if item.get("hand") == "any")
        if len(items) == 2 and any_count == 1 and items[0].get("hand") == "any":
            items = [items[1], items[0]]

        for item in items:
            hand = item.get("hand")
            if hand == "both":
                right_hand = left_hand = item
            elif hand == "left":
                left_hand = item
            elif hand == "right":
                right_hand = item
            elif hand == "any":
                if not right_hand:
                    right_hand = item
                else:
                    left_hand = item

        # Check marriage information.
        marriage_display = "None"
        if p_data.get("marriage"):
            try:
                marriage_user = await self.bot.fetch_user(p_data["marriage"])
                marriage_display = marriage_user.display_name if marriage_user else "None"
            except discord.errors.NotFound:
                marriage_display = "None"
            except Exception:
                marriage_display = "None"

        # Build equipment strings.
        right_hand_str = (
            f"{right_hand['name']} - {self._format_stat_value(self._effective_item_primary_stat(right_hand))}"
            if right_hand
            else _("None Equipped")
        )
        left_hand_str = (
            f"{left_hand['name']} - {self._format_stat_value(self._effective_item_primary_stat(left_hand))}"
            if left_hand
            else _("None Equipped")
        )
        level = rpgtools.xptolevel(p_data["xp"])

        # Create the embed and add well-organized fields.
        embed = discord.Embed(
            colour=colour, title=f"{target_user.display_name}'s Profile", description=f"Character: {p_data['name']}"
        )
        embed.set_thumbnail(url=target_user.display_avatar.url)

        # A declared specialization replaces the class name at final evolution
        class_display = p_data.get("class", [])
        spec_cog = self.bot.get_cog("Specializations")
        if spec_cog:
            class_display = await spec_cog.get_spec_display_classes(
                target_user.id, class_display
            )

        # General Information field.
        general_info = (
            f"**Money:** ${p_data['money']}\n"
            f"**Level:** {level}\n"
            f"**Pet:** {pet}\n"
            f"**Marriage:** {marriage_display}\n"
            f"**Class:** {' / '.join(class_display) or 'N/A'}\n"
            f"**Ascension:** {ascension_title}\n"
            f"{court_title_line}"
            f"**Race:** {p_data['race']}\n"
            f"**PvP Wins:** {p_data['pvpwins']}\n"
            f"**Guild:** {guild or 'None'}"
        )
        embed.add_field(name=_("General"), value=general_info, inline=False)

        # Ranks as an inline field.
        ranks_info = f"**Richest:** {rank_money}\n**XP:** {rank_xp}"
        embed.add_field(name=_("Ranks"), value=ranks_info, inline=True)

        # Equipment field as another inline field.
        equipment_info = f"**Right Hand:** {right_hand_str}\n**Left Hand:** {left_hand_str}"
        embed.add_field(name=_("Equipment"), value=equipment_info, inline=True)

        # Mission field if available.
        if mission:
            embed.add_field(name=_("Mission"), value=f"{mission[0]} - {timeleft}", inline=False)

        # Optionally, include a footer.
        embed.set_footer(text=f"User ID: {target_user.id}")

        await ctx.send(embed=embed)

    @commands.group(
        name="profilerpg",
        aliases=["prpg", "rpgprofile"],
        brief=_("View someone's profile as an RPG stat card"),
        invoke_without_command=True,
    )
    @locale_doc
    async def profilerpg(self, ctx, *, target: str = None):
        _(
            """`[target]` - The person whose profile card to view

            Render a high-detail RPG profile card with avatar, progression, combat stats, gear, ranks, and quest info."""
        )
        await self._send_profile_rpg(ctx, target)

    @profilerpg.command(name="themes", aliases=["wardrobe"])
    @checks.has_char()
    async def prpg_themes(self, ctx):
        """Browse, preview and equip themes you own. Discover more through gameplay."""
        state = await sync_theme_unlocks(self.bot.pool, ctx.author.id)
        if state is None:
            return await ctx.send("You need a character to collect themes.")
        view = ProfileThemePicker(ctx, state, self._send_profile_rpg)
        await view.send()

    @profilerpg.command(name="theme")
    @checks.has_char()
    async def prpg_theme(self, ctx, *, name: str = None):
        """Equip an unlocked theme by key or full name. Use prpg themes to browse."""
        if name is None:
            return await ctx.invoke(self.prpg_themes)
        theme = resolve_theme(name)
        if theme is None:
            return await ctx.send(f"Choose a theme you own from `{ctx.clean_prefix}prpg themes`.")
        try:
            saved = await save_theme(self.bot.pool, ctx.author.id, theme)
        except ThemeLocked:
            return await ctx.send(f"Choose a theme you own from `{ctx.clean_prefix}prpg themes`.")
        if not saved:
            return await ctx.send("You need a character to equip a theme.")
        await ctx.send(f"{theme.emoji} **{theme.name}** equipped. Use `{ctx.clean_prefix}prpg` to view it.")

    @profilerpg.command(name="preview")
    @checks.has_char()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def prpg_preview(self, ctx, *, name: str):
        """Preview an owned theme on your own card without changing your saved choice."""
        theme = resolve_theme(name)
        if theme is None:
            return await ctx.send(f"Choose a theme you own from `{ctx.clean_prefix}prpg themes`.")
        await self._send_profile_rpg(ctx, None, theme_key=theme.key)

    @commands.command(name="gmprpgtheme", hidden=True)
    @is_gm()
    async def gm_prpg_theme(self, ctx, target: UserWithCharacter, *, name: str):
        """Permanently award one cosmetic: gmprpgtheme @player <theme>."""
        theme = resolve_theme(name)
        if theme is None:
            return await ctx.send(f"Unknown theme. Choose: {', '.join(THEMES)}.")
        if not await grant_theme(self.bot.pool, target.id, theme, f"gm:{ctx.author.id}"):
            return await ctx.send("That player no longer has a character.")
        await ctx.send(f"Awarded **{theme.name}** to **{discord.utils.escape_markdown(str(target))}**.",
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="gmtranscendent", aliases=["gmrandomtranscendent"], hidden=True)
    @is_gm()
    async def gm_transcendent(self, ctx, target: UserWithCharacter):
        """Award one random Transcendent theme the player does not own yet: gmtranscendent @player."""
        key = await grant_random_theme(self.bot.pool, target.id, "Transcendent", f"gm:{ctx.author.id}")
        name = discord.utils.escape_markdown(str(target))
        if key is None:
            return await ctx.send("That player no longer has a character.")
        if not key:
            return await ctx.send(f"**{name}** already owns every Transcendent theme.",
                                  allowed_mentions=discord.AllowedMentions.none())
        await ctx.send(theme_drop_message(key, ctx.clean_prefix, recipient=f"**{name}**"),
                       allowed_mentions=discord.AllowedMentions.none())

    # No "gmevent" alias: the Game Master cog already owns $gmevent.
    # The check is repeated on every subcommand: discord.py doesn't run a group's checks for them.
    @commands.group(name="gmeventtheme", hidden=True, invoke_without_command=True)
    @commands.check_any(commands.is_owner(), is_gm())
    async def gm_event_theme(self, ctx):
        """Manage event-only profile themes defined in EVENT_THEMES (cogs/profile/themes.py)."""
        p = ctx.clean_prefix
        await ctx.send(
            "**Event themes**\n"
            f"`{p}gmeventtheme list` - every event theme defined in code\n"
            f"`{p}gmeventtheme preview <theme>` - render it on your own card (does not grant)\n"
            f"`{p}gmeventtheme give @player [@player ...] <theme>` - award it permanently\n"
            "Add new ones in the EVENT THEMES section of `cogs/profile/themes.py`, then reload Profile."
        )

    def _event_theme_or_none(self, name):
        theme = resolve_theme(name)
        return theme if theme is not None and theme.is_event else None

    @gm_event_theme.command(name="list")
    @commands.check_any(commands.is_owner(), is_gm())
    async def gm_event_theme_list(self, ctx):
        events = [theme for theme in THEMES.values() if theme.is_event]
        if not events:
            return await ctx.send("No event themes yet. Add one to EVENT_THEMES in `cogs/profile/themes.py`.")
        embed = discord.Embed(title="Event profile themes", colour=int(events[-1].accent.lstrip("#"), 16))
        for theme in events[-25:]:
            art = "art ✓" if (THEME_ASSET_ROOT / f"{theme.key}.png").is_file() else "no art (plain banner)"
            flag = f" · auto when `profile.{theme.unlock_flag}` is true" if theme.unlock_flag else ""
            embed.add_field(name=f"{theme.emoji} {theme.name}"[:256],
                            value=f"`{theme.key}` · {theme.event} · {art}{flag}"[:1024], inline=False)
        if len(events) > 25:
            embed.set_footer(text=f"Showing the newest 25 of {len(events)}.")
        await ctx.send(embed=embed)

    @gm_event_theme.command(name="preview")
    @commands.check_any(commands.is_owner(), is_gm())
    async def gm_event_theme_preview(self, ctx, *, name: str):
        theme = self._event_theme_or_none(name)
        if theme is None:
            return await ctx.send(f"Unknown event theme. See `{ctx.clean_prefix}gmeventtheme list`.")
        await self._send_profile_rpg(ctx, None, theme_key=theme.key, gm_preview=True)

    @gm_event_theme.command(name="give", aliases=["grant", "award"])
    @commands.check_any(commands.is_owner(), is_gm())
    async def gm_event_theme_give(self, ctx, targets: commands.Greedy[MentionOrUserId], *, name: str):
        theme = self._event_theme_or_none(name)
        if theme is None:
            return await ctx.send(f"Unknown event theme. See `{ctx.clean_prefix}gmeventtheme list`.")
        if not targets:
            return await ctx.send(f"Mention at least one player: `{ctx.clean_prefix}gmeventtheme give @player {theme.key}`.")
        awarded, missing = [], []
        for user_id in dict.fromkeys(target.id for target in targets):
            ok = await grant_theme(self.bot.pool, user_id, theme, f"event:{theme.key}:gm:{ctx.author.id}")
            (awarded if ok else missing).append(f"<@{user_id}>")
        lines = []
        if awarded:
            lines.append(f"{theme.emoji} Awarded **{theme.name}** to: {', '.join(awarded)}")
        if missing:
            lines.append(f"No character, skipped: {', '.join(missing)}")
        await ctx.send("\n".join(lines)[:2000], allowed_mentions=discord.AllowedMentions.none())

    async def _send_profile_rpg(self, ctx, target=None, *, theme_key=None, gm_preview=False, preview_caption=None):
        # Shared boundary for both the preview command and wardrobe callbacks.
        # Check the requesting player's ownership before loading or rendering art.
        # gm_preview is only passed by the GM-gated gmeventtheme preview command.
        if theme_key is not None and gm_preview:
            target = None
        elif theme_key is not None:
            theme_state = await sync_theme_unlocks(self.bot.pool, ctx.author.id)
            if theme_state is None or theme_key not in theme_state.unlocked:
                return await ctx.send(f"Choose a theme you own from `{ctx.clean_prefix}prpg themes`.")
            target = None
        user = await self._resolve_profile_target_user(ctx, target)
        if not user:
            return await ctx.send(_("Unknown User"))

        rank_money, rank_xp = await self.bot.get_ranks_for(user)
        items = await self.bot.get_equipped_items_for(user)
        items = await self._apply_item_progression_to_items(user.id, items)

        async with self.bot.pool.acquire() as conn:
            profile_data = await conn.fetchrow(
                'SELECT * FROM profile WHERE "user" = $1 OR discordtag = $2',
                user.id,
                user.display_name,
            )
            if not profile_data:
                return await ctx.send(
                    _("**{target}** does not have a character.").format(target=user)
                )

            synced_badges = await self._sync_auto_profile_badges(
                user_id=user.id,
                badges_raw=profile_data["badges"],
                profile_xp=profile_data["xp"],
                conn=conn,
            )
            profile_data = dict(profile_data)
            profile_data["badges"] = synced_badges.to_db()
            ascension_record = await conn.fetchrow(
                f'SELECT mantle, enabled FROM {ASCENSION_TABLE_NAME} WHERE user_id = $1;',
                user.id,
            )
            profile_data["ascension_mantle"] = None if ascension_record is None else ascension_record["mantle"]
            profile_data["ascension_enabled"] = True if ascension_record is None else bool(ascension_record["enabled"])
            jury_title_unlocked = await conn.fetchval(
                'SELECT shop_title_unlocked FROM jurytower WHERE id = $1;',
                user.id,
            )
            profile_data["jury_title"] = JURY_COSMETIC_TITLE if jury_title_unlocked else ""

            mission = await self.bot.get_adventure(user)
            guild_name = await conn.fetchval(
                'SELECT name FROM guild WHERE "id" = $1;',
                profile_data["guild"],
            )
            raid_attack, raid_defense = await self.bot.get_raidstats(user, conn=conn)
            amulet_data = await conn.fetchrow(
                'SELECT * FROM amulets WHERE "user_id" = $1 AND equipped = true ORDER BY id DESC LIMIT 1;',
                user.id,
            )
            pet_data = await conn.fetchrow(
                'SELECT * FROM monster_pets WHERE "user_id" = $1 AND equipped = true;',
                user.id,
            )
            pet_data = dict(pet_data) if pet_data else None
            pet_data = mask_pet_record_for_display(self.bot, pet_data)
            tiamat_player = await conn.fetchrow(
                'SELECT charimg, display_name FROM tiamat_players WHERE profile_user = $1 LIMIT 1;',
                user.id,
            )
            tiamat_player = dict(tiamat_player) if tiamat_player else None
            pet_name = (
                get_pet_display_name(
                    self.bot,
                    pet_data.get("name") or pet_data.get("default_name") or "None",
                )
                if pet_data
                else "None"
            )
            level = int(rpgtools.xptolevel(self._safe_int(profile_data.get("xp"), 0)))
            base_hp = self._safe_float(profile_data.get("health"), 0.0)
            stat_hp = self._safe_float(profile_data.get("stathp"), 0.0) * rpgtools.STAT_HEALTH_PER_POINT
            level_hp = 200.0 + (level * 15.0)
            amulet_hp = self._safe_float(amulet_data.get("hp"), 0.0) if amulet_data else 0.0
            total_health = base_hp + stat_hp + level_hp + amulet_hp

        marriage_name = None
        if profile_data.get("marriage"):
            marriage_name = await rpgtools.lookup(
                self.bot,
                profile_data["marriage"],
                return_none=True,
            )

        try:
            profile_data["supporter"] = await self.bot.get_supporter_status(user.id)
        except Exception:
            _log.exception("Supporter status lookup failed for %s", user.id)
            profile_data["supporter"] = None

        # Ordinary profiles also use permanent ownership when others view them.
        if theme_key is None:
            theme_state = await sync_theme_unlocks(self.bot.pool, user.id)
            profile_data["prpg_theme"] = theme_state.current if theme_state else "classic"

        image_buffer = await self._build_profile_rpg_card(
            user=user,
            profile=profile_data,
            items=items,
            rank_money=rank_money,
            rank_xp=rank_xp,
            guild_name=guild_name,
            mission=mission,
            pet_name=pet_name,
            marriage_name=marriage_name,
            pet_data=pet_data,
            raid_attack=raid_attack,
            raid_defense=raid_defense,
            total_health=total_health,
            amulet_data=amulet_data,
            tiamat_player=tiamat_player,
            theme_key=theme_key,
        )
        if gm_preview:
            # An event cog showing a player its reward says so in its own words.
            caption = preview_caption or f"GM preview: **{THEMES[theme_key].name}** (not granted or equipped)."
        elif theme_key:
            caption = (f"Preview: **{THEMES[theme_key].name}**. "
                       f"Equip with `{ctx.clean_prefix}prpg theme {theme_key}`")
        else:
            caption = _("Your RPG Profile Card:")
        await ctx.send(
            caption,
            file=discord.File(
                fp=image_buffer,
                filename=f"profile_rpg_{user.id}.jpg",
            ),
        )

    @checks.has_char()
    @commands.command(brief=_("Show your current luck"))
    @locale_doc
    async def luck(self, ctx):
        _(
            """Shows your current luck value.

            Luck updates once a week for everyone, usually on Monday. It depends on your God.
            Luck influences your adventure survival chances as well as the rewards.

            Luck is decided randomly within the Gods' luck boundaries. You can find your God's boundaries [here](https://wiki.idlerpg.xyz/index.php?title=Gods#List_of_Deities).

            If you have enough favor to place in the top 25 followers, you will gain additional luck:
              - The top 25 to 21 will gain +0.1 luck
              - The top 20 to 16 will gain +0.2 luck
              - The top 15 to 11 will gain +0.3 luck
              - The top 10 to 6 will gain +0.4 luck
              - The top 5 to 1 will gain +0.5 luck

            If you follow a new God (or become Godless), your luck will not update instantly, it will update with everyone else's luck on Monday."""
        )
        try:
            luck_value = float(ctx.character_data["luck"])  # Convert Decimal to float
            if luck_value <= 0.3:
                Luck = 20
            else:
                Luck = ((luck_value - 0.3) / (1.5 - 0.3)) * 80 + 20  # Linear interpolation between 20% and 100%
            Luck = round(Luck, 2)  # Round to two decimal places
            luck_booster = await self.bot.get_booster(ctx.author, "luck")
            if luck_booster:
                Luck += Luck * 0.25  # Add 25% if luck booster is true
                Luck = min(Luck, 100)  # Cap luck at 100%

            if luck_booster:
                calcluck = luck_value * 1.25
            else:
                calcluck = luck_value

            # Assuming Luck is a decimal.Decimal object
            flipped_luck = 100 - float(Luck)
            if flipped_luck < 0:
                flipped_luck = float(0)
            await ctx.send(
                _(
                    "Your current luck multiplier is `{luck}x.` "
                    "This makes your trip chance: `{trip}%`"
                ).format(
                    luck=round(calcluck, 2),
                    trip=round(float(flipped_luck), 2),
                )
            )
        except Exception as e:
            await ctx.send(e)

    @checks.has_char()
    @commands.command(
        aliases=["money", "e", "balance", "bal"], brief=_("Shows your balance")
    )
    @locale_doc
    async def economy(self, ctx):
        _(
            """Shows the amount of money you currently have.

            Among other ways, you can get more money by:
              - Playing adventures
              - Selling unused equipment
              - Gambling"""
        )
        await ctx.send(
            _("You currently have **${money}**, {author}!").format(
                money=ctx.character_data["money"], author=ctx.author.mention
            )
        )



    @checks.has_char()
    @commands.command(brief=_("Show a player's current XP"))
    @locale_doc
    async def xp(self, ctx, user: UserWithCharacter = None):
        _(
            """`[user]` - The player whose XP and level to show; defaults to oneself

            Show a player's XP and level.

            You can gain more XP by:
              - Completing adventures
              - Exchanging loot items for XP"""
        )
        user = user or ctx.author
        if user.id == ctx.author.id:
            points = ctx.character_data["xp"]
            await ctx.send(
                _(
                    "You currently have **{points} XP**, which means you are on Level"
                    " **{level}**. Missing to next level: **{missing}**"
                ).format(
                    points=points,
                    level=rpgtools.xptolevel(points),
                    missing=rpgtools.xptonextlevel(points),
                )
            )
        else:
            points = ctx.user_data["xp"]
            await ctx.send(
                _(
                    "{user} has **{points} XP** and is on Level **{level}**. Missing to"
                    " next level: **{missing}**"
                ).format(
                    user=user,
                    points=points,
                    level=rpgtools.xptolevel(points),
                    missing=rpgtools.xptonextlevel(points),
                )
            )

    def _armory_item_name(self, item) -> str:
        from classes.equipment.definitions import QUALITY_TIER_NAME, item_tier

        marks = []
        tier = item_tier(item) if item.get("armory_kind") == "armor" else None
        if tier:
            marks.append(f"✦ **{QUALITY_TIER_NAME[tier]}**")
        if item.get("bound"):
            marks.append("(bound)")
        if item.get("locked"):
            marks.append("🔒")
        if item.get("equipped"):
            marks.append("(**Equipped**)")
        suffix = f" {' '.join(marks)}" if marks else ""
        return f"{item['name']}{suffix}"

    def _armor_stat_block(self, item) -> str:
        from classes.equipment.attunement import ATTUNEMENT_CAP
        from classes.equipment.definitions import quality_band

        blessing = self._format_stat_value(float(item.get("offense_value") or 0) * 100)
        ward = self._format_stat_value(item.get("defense_value"))
        quality = int(item.get("value") or 0)
        band = quality_band(quality)
        from classes.equipment.definitions import QUALITY_TIER_NAME, item_tier

        if roll_tier := item_tier(item):
            band = f"{band} · ✦ {QUALITY_TIER_NAME[roll_tier]} (natural {int(item.get('rolled_quality') or quality)})"
        refinement = int(item.get("refinement") or 0)
        return (
            f"Damage: `{blessing}%`\n"
            f"Armor: `{ward}`\n"
            f"Rarity: {item.get('rarity') or 'Common'}\n"
            f"Quality: {band} {quality}\n"
            f"Temper: +{refinement}\n"
            f"Attunement: {int(item.get('attunement') or 0)}/{ATTUNEMENT_CAP}\n"
            f"Enchantments: {item.get('enchantments') or 'None'}"
        )

    def _armory_armor_value(self, item) -> str:
        from classes.equipment.attunement import ATTUNEMENT_CAP
        from classes.equipment.definitions import quality_band

        blessing = self._format_stat_value(float(item.get("offense_value") or 0) * 100)
        ward = self._format_stat_value(item.get("defense_value"))
        quality = int(item.get("value") or 0)
        band = quality_band(quality)
        from classes.equipment.definitions import QUALITY_TIER_NAME, item_tier

        if roll_tier := item_tier(item):
            band = f"{band} · ✦ {QUALITY_TIER_NAME[roll_tier]} (natural {int(item.get('rolled_quality') or quality)})"
        refinement = int(item.get("refinement") or 0)
        discovery = "\nSignature: *Bound discovery*" if item.get("fully_rolled") else ""
        piece = item.get("type") or "Armor"
        slot = item.get("slot") or item.get("hand") or "chest"
        return (
            f"ID: `{item['id']}`, Element: `{item.get('element')}` "
            f"Type: `{piece}` (uses {slot} slot) Rarity: `{item.get('rarity') or 'Common'}` "
            f"with Damage: `{blessing}%` "
            f"Armor: `{ward}` Temper: `+{refinement}` "
            f"Attunement: `{int(item.get('attunement') or 0)}/{ATTUNEMENT_CAP}`. "
            f"Quality: `{quality}` ({band})\n"
            f"Enchantments: `{item.get('enchantments') or 'None'}`{discovery}"
        )

    def _armory_armor_row(self, item) -> dict:
        from classes.equipment.definitions import SLOT_NOUN

        offense = float(item.get("offense_value") or 0)
        defense = float(item.get("defense_value") or 0)
        slot = str(item.get("slot") or "chest")
        return {
            "armory_kind": "armor",
            "armory_key": f"armor:{item['id']}",
            "id": int(item["id"]),
            "name": item["name"],
            "equipped": bool(item.get("equipped")),
            "locked": bool(item.get("locked")),
            "bound": bool(item.get("bound")),
            "fully_rolled": bool(item.get("fully_rolled")),
            "archetype": str(item.get("archetype") or "").lower(),
            "element": str(item.get("archetype") or "").title(),
            "rarity": str(item.get("rarity") or "common").title(),
            "type": SLOT_NOUN.get(slot, slot.title()),
            "slot": slot,
            "hand": slot,
            "offense_value": offense,
            "defense_value": defense,
            "refinement": int(item.get("refinement") or 0),
            "attunement": int(item.get("attunement") or 0),
            "value": int(item.get("quality") or 0),
            "rolled_quality": item.get("rolled_quality"),
            "sort_stat": defense + offense * 100,
            "signature": None,
        }

    async def _fetch_armory_armor(self, user_id: int, lowest: int, highest: int, slot: str | None = None) -> list[dict]:
        if not getattr(self.bot, "equipment_combat_enabled", False):
            return []
        rows = await self.bot.pool.fetch(
            """
            SELECT i.*, (l.equipment_id IS NOT NULL) AS equipped
              FROM equipment_items i
              LEFT JOIN equipment_loadout l ON l.equipment_id = i.id
             WHERE i.owner_id = $1
               AND ($2::text IS NULL OR i.slot = $2)
             ORDER BY equipped DESC, i.quality DESC, i.id DESC
            """,
            user_id,
            slot,
        )
        from classes.equipment.definitions import MODIFIERS

        modifier_rows = []
        if rows:
            modifier_rows = await self.bot.pool.fetch(
                """
                SELECT equipment_id, modifier_id
                  FROM equipment_modifiers
                 WHERE equipment_id = ANY($1::bigint[])
                 ORDER BY id
                """,
                [int(row["id"]) for row in rows],
            )
        names_by_id = {}
        for modifier in modifier_rows:
            spec = MODIFIERS.get(str(modifier["modifier_id"]))
            label = spec["name"] if spec else str(modifier["modifier_id"]).replace("_", " ").title()
            names_by_id.setdefault(int(modifier["equipment_id"]), []).append(label)
        visible = []
        for row in rows:
            item = self._armory_armor_row(dict(row))
            names = names_by_id.get(item["id"], [])
            item["enchantments"] = ", ".join(names) if names else "None"
            item["has_enchantment"] = bool(names)
            if item["equipped"] or lowest <= item["sort_stat"] <= highest:
                visible.append(item)
        return visible

    async def _fetch_salvage_candidates(self, user_id: int) -> list[dict]:
        """Fresh rows for a Salvage All preview: worn, listed, and lock state from the database."""
        rows = await self.bot.pool.fetch(
            """
            SELECT i.id, i.name, i.rarity, i.archetype, i.slot, i.quality,
                   i.refinement, i.fully_rolled, i.locked, i.rolled_quality,
                   (l.equipment_id IS NOT NULL) AS equipped,
                   (m.equipment_id IS NOT NULL) AS listed
              FROM equipment_items i
              LEFT JOIN equipment_loadout l ON l.equipment_id = i.id
              LEFT JOIN equipment_market m ON m.equipment_id = i.id
             WHERE i.owner_id = $1
             ORDER BY i.id
            """,
            int(user_id),
        )
        return [dict(row) for row in rows]

    def invembed(self, ctx, ret, currentpage, maxpage, title=None, search=None):
        result = discord.Embed(
            title=title or _("{user}'s inventory includes").format(user=ctx.disp),
            colour=discord.Colour.blurple(),
        )
        for weapon in ret:
            if weapon.get("armory_kind") == "armor":
                result.add_field(
                    name=self._armory_item_name(weapon),
                    value=self._armory_armor_value(weapon),
                    inline=False,
                )
                continue
            if weapon["equipped"]:
                eq = _("(**Equipped**)")
            else:
                eq = ""

            # Check if the weapon is locked and add "(locked)" if true
            locked_status = " (locked)" if weapon.get('locked', False) else ""

            progression_bonus = self._decimal_or_zero(
                weapon.get("progression_bonus_pct")
            )
            progression_text = (
                f" (+{float(progression_bonus * 100):.1f}% progression)"
                if progression_bonus > 0
                else ""
            )
            statstr = (
                _("Damage: `{damage}`").format(
                    damage=self._format_stat_value(
                        self._effective_item_damage(weapon)
                    )
                )
                if weapon["type"] != "Shield"
                else _("Armor: `{armor}`").format(
                    armor=self._format_stat_value(
                        self._effective_item_armor(weapon)
                    )
                )
            ) + progression_text
            signature = (
                _("\nSignature: *{signature}*").format(signature=y)
                if (y := weapon["signature"])
                else ""
            )

            result.add_field(
                name=f"{weapon['name']}{locked_status} {eq}",  # Append (locked) if the item is locked
                value=_(
                    "ID: `{id}`, Element: `{element}` Type: `{type_}` (uses {hand} hand(s)) with {statstr}."
                    " Value is **${value}**{signature}"
                ).format(
                    id=weapon["id"],
                    element=weapon["element"],
                    type_=weapon["type"],
                    hand=weapon["hand"],
                    statstr=statstr,
                    value=weapon["value"],
                    signature=signature,
                ),
                inline=False,
            )

        footer = _("Page {page} of {maxpages}").format(page=currentpage + 1, maxpages=maxpage + 1)
        if search:
            footer += f" · Search: {search}"
        result.set_footer(text=footer)
        return result

    def _inventory_chunk_lines(self, lines: list[str], *, limit: int = 950) -> list[str]:
        if not lines:
            return []
        chunks_out = []
        chunk = []
        current_length = 0
        for line in lines:
            addition = len(line) + (2 if chunk else 0)
            if chunk and current_length + addition > limit:
                chunks_out.append("\n\n".join(chunk))
                chunk = [line]
                current_length = len(line)
            else:
                chunk.append(line)
                current_length += addition
        if chunk:
            chunks_out.append("\n\n".join(chunk))
        return chunks_out

    def _get_amulet_recycle_refund(self, amulet_type_key: str, tier: int) -> dict[str, int]:
        amulet_cog = self.bot.get_cog("AmuletCrafting")
        if amulet_cog is None:
            return {}
        recipe = (
            getattr(amulet_cog, "AMULET_RECIPES", {})
            .get(str(amulet_type_key).lower(), {})
            .get(int(tier), {})
        )
        if not recipe:
            return {}
        refund = {}
        for resource, amount in recipe.items():
            amount = int(amount or 0)
            if amount <= 0:
                continue
            refund[resource] = max(1, int(amount * 0.7))
        return refund

    def _format_amulet_recycle_refund(self, refund: dict[str, int]) -> str:
        if not refund:
            return "No recycle refund is available."
        return "\n".join(
            f"{amount}x {resource.replace('_', ' ').title()}"
            for resource, amount in refund.items()
        )

    def _build_inventory_categories(
        self,
        amulets,
        profile_row,
        premium_consumables,
        god_shards,
        key_items,
        active_elixirs=None,
    ) -> list[dict]:
        categories = []
        profile_data = dict(profile_row) if profile_row else {}

        amulet_lines = []
        amulet_entries = []
        for raw_amulet in amulets:
            amulet = dict(raw_amulet)
            amulet_type_key = str(amulet.get("type") or "unknown").lower()
            amulet_type = amulet_type_key.title()
            tier = int(amulet.get("tier") or 0)
            amulet_id = int(amulet["id"])
            equipped = bool(amulet.get("equipped"))
            status = "Equipped" if equipped else "Stored"
            amulet_name = f"Tier {tier} {amulet_type} Amulet"
            refund = self._get_amulet_recycle_refund(amulet_type_key, tier)
            amulet_emoji = INVENTORY_EMOJI.get(f"amulet:{amulet_type_key}", INVENTORY_EMOJI["category:amulets"])
            amulet_lines.append(
                f"{amulet_emoji} **{amulet_name}** (ID: {amulet_id}) [{status}]\n"
                f"HP +{int(amulet.get('hp') or 0)} | DEF +{int(amulet.get('defense') or 0)} | "
                f"ATK +{int(amulet.get('attack') or 0)} | ${int(amulet.get('value') or 0):,}"
            )
            amulet_entries.append(
                {
                    "kind": "amulet",
                    "entry_key": f"amulet:{amulet_id}",
                    "emoji": amulet_emoji,
                    "select_label": f"{amulet_name} #{amulet_id}",
                    "select_description": f"{status} • HP +{int(amulet.get('hp') or 0)} • ATK +{int(amulet.get('attack') or 0)}",
                    "name": amulet_name,
                    "amulet_id": amulet_id,
                    "amulet_type_key": amulet_type_key,
                    "amulet_type": amulet_type,
                    "tier": tier,
                    "hp": int(amulet.get("hp") or 0),
                    "attack": int(amulet.get("attack") or 0),
                    "defense": int(amulet.get("defense") or 0),
                    "value": int(amulet.get("value") or 0),
                    "equipped": equipped,
                    "recycle_enabled": bool(refund),
                    "refund_preview": self._format_amulet_recycle_refund(refund),
                }
            )
        if amulet_entries:
            categories.append(
                {
                    "key": "amulets",
                    "label": "Amulets",
                    "description": "Amulets you own, including equipped and stored pieces.",
                    "summary_chunks": self._inventory_chunk_lines(amulet_lines),
                    "entries": amulet_entries,
                }
            )

        premium_quantities = {
            str(row["consumable_type"]): int(row["quantity"] or 0)
            for row in premium_consumables
        }
        potion_definitions = (
            {
                "entry_key": "potion:ascension",
                "name": "Ascension Reset Potion",
                "quantity": int(profile_data.get("ascension_reset_potions") or 0),
                "description": "Clears your chosen ascension so you can choose a new mantle at level 100+.",
                "summary": "Resets your ascension after confirmation; keeps your classes and stats.",
                "consume_key": "ascension",
                "usage_command": "ascension",
                "button_enabled": True,
                "action_text": "Drink it to reset your ascension after confirmation.",
                "button_note": "",
            },
            {
                "entry_key": "potion:reset",
                "name": "Reset Potion",
                "quantity": int(profile_data.get("resetpotion") or 0),
                "description": "Returns all allocated stat points to your unspent pool.",
                "summary": "Refunds allocated stat points after confirmation.",
                "consume_key": "reset",
                "usage_command": "reset",
                "button_enabled": True,
                "action_text": "Drink it to refund your stat build after a confirmation prompt.",
                "button_note": "",
            },
            {
                "entry_key": "potion:candy",
                "name": "Level Candy",
                "quantity": int(profile_data.get("levelcandy") or 0),
                "description": "A sweet that instantly grants one level.",
                "summary": "Grants one level after confirmation.",
                "consume_key": "candy",
                "usage_command": "candy",
                "button_enabled": True,
                "action_text": "Consumes after confirmation and grants one level.",
                "button_note": "",
            },
            {
                "entry_key": "potion:highcandy",
                "name": "Super Level Candy",
                "quantity": int(profile_data.get("highqualitylevelcandy") or 0),
                "description": "A stronger candy that grants two levels.",
                "summary": "Grants two levels after confirmation.",
                "consume_key": "highcandy",
                "usage_command": "highcandy",
                "button_enabled": True,
                "action_text": "Consumes after confirmation and grants two levels.",
                "button_note": "",
            },
            {
                "entry_key": "potion:pet_age_potion",
                "name": "Pet Age Potion",
                "quantity": premium_quantities.get("pet_age_potion", 0),
                "description": "Instantly ages one pet.",
                "summary": "Requires a pet target.",
                "consume_key": "petage",
                "usage_command": "petage <pet_id>",
                "button_enabled": False,
                "action_text": "This potion needs a pet target before it can be used.",
                "button_note": "Use `$consume petage <pet_id>`.",
            },
            {
                "entry_key": "potion:pet_speed_growth_potion",
                "name": "Pet Speed Growth Potion",
                "quantity": premium_quantities.get("pet_speed_growth_potion", 0),
                "description": "Doubles one pet's growth speed.",
                "summary": "Requires a pet target.",
                "consume_key": "petspeed",
                "usage_command": "petspeed <pet_id>",
                "button_enabled": False,
                "action_text": "This potion needs a pet target before it can be used.",
                "button_note": "Use `$consume petspeed <pet_id>`.",
            },
            {
                "entry_key": "potion:pet_xp_potion",
                "name": "Pet XP Potion",
                "quantity": premium_quantities.get("pet_xp_potion", 0),
                "description": "Gives one pet a permanent x2 pet-care XP bonus.",
                "summary": "Requires a pet target.",
                "consume_key": "petxp",
                "usage_command": "petxp <pet_id>",
                "button_enabled": False,
                "action_text": "This potion needs a pet target before it can be used.",
                "button_note": "Use `$consume petxp <pet_id>`.",
            },
            {
                "entry_key": "potion:pet_mind_wipe",
                "name": "Pet Mind Wipe",
                "quantity": premium_quantities.get("pet_mind_wipe", 0),
                "description": "Resets learned pet skills.",
                "summary": "Starts the pet skill reset flow.",
                "consume_key": "petmindwipe",
                "usage_command": "petmindwipe",
                "button_enabled": True,
                "action_text": "Starts the pet skill reset flow in this channel.",
                "button_note": "",
            },
            {
                "entry_key": "potion:pet_element_scroll",
                "name": "Pet Element Scroll",
                "quantity": premium_quantities.get("pet_element_scroll", 0),
                "description": "Changes a pet's element.",
                "summary": "Requires a pet target and element.",
                "consume_key": "petelement",
                "usage_command": "petelement <pet_id> <element>",
                "button_enabled": False,
                "action_text": "This scroll needs a pet target and a new element.",
                "button_note": "Use `$consume petelement <pet_id> <element>`.",
            },
            {
                "entry_key": "potion:weapon_element_scroll",
                "name": "Weapon Element Scroll",
                "quantity": premium_quantities.get("weapon_element_scroll", 0),
                "description": "Changes a weapon's element.",
                "summary": "Requires a weapon target and element.",
                "consume_key": "weapelement",
                "usage_command": "weapelement <weapon_id> <element>",
                "button_enabled": False,
                "action_text": "This scroll needs a weapon target and a new element.",
                "button_note": "Use `$consume weapelement <weapon_id> <element>`.",
            },
            {
                "entry_key": "potion:splice_final_potion",
                "name": "Splice Final Potion",
                "quantity": premium_quantities.get("splice_final_potion", 0),
                "description": "Improves a splice result's odds of ending as a [FINAL].",
                "summary": "Used during splice flows.",
                "consume_key": "splicefinal",
                "usage_command": "splicefinal",
                "button_enabled": False,
                "action_text": "This item is tied to splice flows rather than a direct consume action.",
                "button_note": "Direct inventory consume is not wired for this item yet.",
            },
            {
                "entry_key": "potion:theme_trade_contract",
                "name": "Theme Trade-In Contract",
                "quantity": premium_quantities.get("theme_trade_contract", 0),
                "description": "Trade a profile theme you own for a random theme of the same rarity you don't own.",
                "summary": "Swap one owned theme for an unowned one of the same rarity.",
                "consume_key": "tradein",
                "usage_command": "tradein [theme]",
                "button_enabled": True,
                "action_text": "Opens the trade-in contract; it is only used if a trade happens.",
                "button_note": "",
            },
        )

        potion_lines = []
        potion_entries = []
        for definition in potion_definitions:
            quantity = int(definition["quantity"] or 0)
            if quantity < 1:
                continue
            potion_emoji = INVENTORY_EMOJI.get(definition["entry_key"], INVENTORY_EMOJI["category:potions"])
            potion_lines.append(
                f"{potion_emoji} **{definition['name']}** ×{quantity}\n{definition['summary']}"
            )
            potion_entries.append(
                {
                    "kind": "potion",
                    "entry_key": definition["entry_key"],
                    "emoji": potion_emoji,
                    "select_label": f"{definition['name']} ×{quantity}",
                    "select_description": definition["summary"],
                    "name": definition["name"],
                    "description": definition["description"],
                    "quantity": quantity,
                    "consume_key": definition["consume_key"],
                    "usage_command": definition["usage_command"],
                    "button_enabled": (
                        definition["button_enabled"]
                        or definition["consume_key"]
                        in {"petage", "petspeed", "petxp", "petelement", "weapelement"}
                    ),
                    "requires_target": definition["consume_key"]
                    in {"petage", "petspeed", "petxp", "petelement", "weapelement"},
                    "action_text": definition["action_text"],
                    "button_note": definition["button_note"],
                }
            )
        if potion_entries:
            categories.append(
                {
                    "key": "potions",
                    "label": "Potions",
                    "description": "Consumables, scrolls, and other utility items.",
                    "summary_chunks": self._inventory_chunk_lines(potion_lines),
                    "entries": potion_entries,
                }
            )

        # Battle elixirs brewed in the Fables Library ($elixirs to drink them).
        elixir_lines = []
        elixir_entries = []
        for ctype, quantity in sorted(premium_quantities.items()):
            parsed = elixirs.parse_type(ctype)
            if not parsed or quantity <= 0:
                continue
            name = elixirs.label(*parsed, with_emoji=False)
            effect = elixirs.effect_text(*parsed)
            elixir_lines.append(f"{elixirs.emoji(parsed[0])} **{name}** ×{quantity} · {effect}")
            elixir_entries.append(
                {
                    "kind": "elixir",
                    "entry_key": f"elixir:{ctype}",
                    "select_label": f"{name} ×{quantity}"[:100],
                    "select_description": effect[:100],
                    "name": name,
                    "emoji": elixirs.emoji(parsed[0]),
                    "elixir_id": parsed[0],
                    "quality": parsed[1],
                    "description": effect,
                    "quantity": quantity,
                }
            )
        working = [dict(row) for row in (active_elixirs or [])]
        if elixir_entries or working:
            categories.append(
                {
                    "key": "elixirs",
                    "label": "Elixirs",
                    "description": "Battle elixirs brewed in the Fables Library: each lasts 2 hours, two at once.",
                    "summary_chunks": self._inventory_chunk_lines(elixir_lines),
                    "entries": elixir_entries,
                    "working": working,
                }
            )

        key_item_lines = []
        key_item_entries = []
        for raw_item in key_items:
            item = dict(raw_item)
            quantity = int(item.get("quantity") or 0)
            quantity_text = f" x{quantity}" if quantity > 1 else ""
            key_item_lines.append(
                f"**{item['name']}{quantity_text}**\n"
                f"Quest: **{item['quest_name']}**"
            )
            key_item_entries.append(
                {
                    "kind": "key_item",
                    "entry_key": f"key_item:{item['key']}",
                    "select_label": f"{item['name']} x{quantity}",
                    "select_description": f"{item['quest_name']} • quest item",
                    "name": item["name"],
                    "description": item["description"],
                    "quantity": quantity,
                    "quest_key": item["quest_key"],
                    "quest_name": item["quest_name"],
                }
            )
        if key_item_entries:
            categories.append(
                {
                    "key": "key_items",
                    "label": "Key Items",
                    "description": "Quest-bound items kept until a quest turn-in consumes them.",
                    "summary_chunks": self._inventory_chunk_lines(key_item_lines),
                    "entries": key_item_entries,
                }
            )

        shard_lines = []
        if god_shards:
            grouped_shards = {}
            for raw_shard in god_shards:
                shard = dict(raw_shard)
                god_name = shard.get("god_name", "Unknown")
                grouped_shards.setdefault(god_name, []).append(shard)
            for god_name in sorted(grouped_shards.keys()):
                shards_for_god = sorted(
                    grouped_shards[god_name],
                    key=lambda s: s.get("shard_number", 0),
                )
                alignment = shards_for_god[0].get("alignment", "Unknown")
                shard_emoji = INVENTORY_EMOJI.get(f"shard:{alignment}", INVENTORY_EMOJI["category:divine_shards"])
                shard_lines.append(
                    f"{shard_emoji} **{god_name} ({alignment})** [{len(shards_for_god)}/6]\n"
                    + "\n".join(
                        f"Shard {row['shard_number']}: {row['shard_name']}"
                        for row in shards_for_god
                    )
                )
        if shard_lines:
            categories.append(
                {
                    "key": "divine_shards",
                    "label": "Divine Shards",
                    "description": "Your collected PvE god shards and current set progress.",
                    "summary_chunks": self._inventory_chunk_lines(shard_lines),
                    "entries": [],
                    "count": len(god_shards),
                }
            )

        # An icon and a one-line count for each, for the overview and the category menu.

        def plural(count, word):
            return f"{count:,} {word}{'' if count == 1 else 's'}"

        for category in categories:
            entries = category.get("entries", [])
            category.setdefault("emoji", INVENTORY_EMOJI.get(f"category:{category['key']}", "📦"))
            if category["key"] == "amulets":
                overview = f"{plural(len(entries), 'amulet')} · {sum(1 for e in entries if e.get('equipped'))} equipped"
            elif category["key"] == "elixirs":
                overview = f"{plural(sum(int(e['quantity']) for e in entries), 'bottle')} · {len(category.get('working', []))} working"
            elif category["key"] == "divine_shards":
                overview = plural(int(category.get("count") or 0), "shard")
            else:
                overview = plural(sum(int(e.get("quantity") or 1) for e in entries), "item")
            category["overview"] = overview

        return categories

    async def _fetch_inventory_categories(self, user_id: int, *, conn=None) -> list[dict]:
        await ensure_ascension_potions(self.bot)
        local = conn is None
        if local:
            conn = await self.bot.pool.acquire()
        try:
            profile_row = await conn.fetchrow(
                """
                SELECT resetpotion, levelcandy, highqualitylevelcandy
                FROM profile
                WHERE "user" = $1;
                """,
                user_id,
            )
            if not profile_row:
                return []

            profile_row = dict(profile_row)
            profile_row["ascension_reset_potions"] = await conn.fetchval(
                "SELECT quantity FROM ascension_reset_potions WHERE user_id = $1;", user_id
            ) or 0

            amulets = await conn.fetch(
                """
                SELECT *
                FROM amulets
                WHERE user_id = $1
                ORDER BY equipped DESC, tier DESC, id ASC;
                """,
                user_id,
            )
            premium_consumables = await conn.fetch(
                """
                SELECT consumable_type, quantity
                FROM user_consumables
                WHERE user_id = $1 AND quantity > 0
                ORDER BY consumable_type ASC;
                """,
                user_id,
            )
            try:
                god_shards = await conn.fetch(
                    """
                    SELECT god_name, alignment, shard_number, shard_name, obtained_at
                    FROM god_pve_shards
                    WHERE user_id = $1
                    ORDER BY god_name ASC, shard_number ASC
                    """,
                    user_id,
                )
            except Exception:
                god_shards = []

            quests_cog = self.bot.get_cog("Quests")
            if quests_cog is not None:
                key_items = await quests_cog.get_key_items_for_display(
                    user_id,
                    conn=conn,
                )
            else:
                key_items = []

            try:
                active_elixirs = await elixirs.active(conn, user_id)
            except Exception:
                active_elixirs = []
            return self._build_inventory_categories(
                amulets,
                profile_row,
                premium_consumables,
                god_shards,
                key_items,
                active_elixirs,
            )
        finally:
            if local:
                await self.bot.pool.release(conn)

    async def _equip_inventory_amulet(self, user_id: int, amulet_id: int) -> str:
        async with self.bot.pool.acquire() as conn:
            amulet = await conn.fetchrow(
                """
                SELECT *
                FROM amulets
                WHERE id = $1 AND user_id = $2;
                """,
                amulet_id,
                user_id,
            )
            if not amulet:
                return "You don't own this amulet."
            if amulet["equipped"]:
                return "This amulet is already equipped."

            existing_equipped = await conn.fetchrow(
                """
                SELECT *
                FROM amulets
                WHERE user_id = $1 AND equipped = true;
                """,
                user_id,
            )

            message_parts = []
            if existing_equipped:
                await conn.execute(
                    'UPDATE amulets SET equipped = false WHERE id = $1;',
                    existing_equipped["id"],
                )
                message_parts.append(
                    f"Unequipped your Tier {int(existing_equipped['tier'])} {str(existing_equipped['type']).upper()} amulet."
                )

            await conn.execute(
                'UPDATE amulets SET equipped = true WHERE id = $1;',
                amulet_id,
            )
            message_parts.append(
                f"Successfully equipped your Tier {int(amulet['tier'])} {str(amulet['type']).upper()} amulet."
            )
            return " ".join(message_parts)

    async def _unequip_inventory_amulet(self, user_id: int, amulet_id: int) -> str:
        async with self.bot.pool.acquire() as conn:
            amulet = await conn.fetchrow(
                "SELECT * FROM amulets WHERE id=$1 AND user_id=$2;",
                amulet_id,
                user_id,
            )
            if not amulet:
                return "You don't own this amulet."
            if not amulet["equipped"]:
                return "This amulet is already stored."
            await conn.execute(
                "UPDATE amulets SET equipped=FALSE WHERE id=$1 AND user_id=$2;",
                amulet_id,
                user_id,
            )
        return f"Unequipped your Tier {int(amulet['tier'])} {str(amulet['type']).upper()} amulet."

    async def _recycle_inventory_amulet(self, user_id: int, amulet_id: int) -> tuple[bool, str]:
        cooldown_key = "inventory_amulet_recycle"
        cooldown_ttl = await self.bot.redis.execute_command(
            "TTL",
            f"cd:{user_id}:{cooldown_key}",
        )
        if cooldown_ttl != -2 and int(cooldown_ttl) > 0:
            return False, f"You can recycle another amulet in {int(cooldown_ttl)} seconds."

        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                amulet = await conn.fetchrow(
                    """
                    SELECT *
                    FROM amulets
                    WHERE id = $1 AND user_id = $2
                    FOR UPDATE;
                    """,
                    amulet_id,
                    user_id,
                )
                if not amulet:
                    return False, "You don't own this amulet."

                refund = self._get_amulet_recycle_refund(
                    str(amulet["type"] or "").lower(),
                    int(amulet["tier"] or 0),
                )
                if not refund:
                    return False, "This amulet does not have a recycle recipe."

                for resource, amount in refund.items():
                    current_amount = await conn.fetchval(
                        """
                        SELECT amount
                        FROM crafting_resources
                        WHERE user_id = $1 AND resource_type = $2
                        FOR UPDATE;
                        """,
                        user_id,
                        resource,
                    )
                    if current_amount is None:
                        await conn.execute(
                            """
                            INSERT INTO crafting_resources (user_id, resource_type, amount)
                            VALUES ($1, $2, $3);
                            """,
                            user_id,
                            resource,
                            amount,
                        )
                    else:
                        await conn.execute(
                            """
                            UPDATE crafting_resources
                            SET amount = amount + $1
                            WHERE user_id = $2 AND resource_type = $3;
                            """,
                            amount,
                            user_id,
                            resource,
                        )

                await conn.execute(
                    'DELETE FROM amulets WHERE id = $1 AND user_id = $2;',
                    amulet_id,
                    user_id,
                )
                await self.sanitize_presets_for_user(user_id, conn=conn)

        await self.bot.set_cooldown(user_id, 180, identifier=cooldown_key)
        refund_text = ", ".join(
            f"{amount}x {resource.replace('_', ' ').title()}"
            for resource, amount in refund.items()
        )
        return (
            True,
            f"Recycled your Tier {int(amulet['tier'])} {str(amulet['type']).upper()} amulet and refunded {refund_text}.",
        )

    async def _invoke_consume_from_inventory(
        self,
        ctx,
        consume_key: str,
        target: str | None = None,
        extra: str | None = None,
    ) -> tuple[bool, str | None]:
        consume_command = self.bot.get_command("consume")
        if consume_command is None:
            return False, "The consume command is unavailable right now."

        original_command = ctx.command
        try:
            ctx.command = consume_command
            try:
                allowed = await consume_command.can_run(ctx)
            except commands.CommandOnCooldown as exc:
                return False, f"`$consume` is on cooldown for {int(math.ceil(exc.retry_after))} more seconds."
            except commands.CheckFailure as exc:
                message = str(exc).strip() or "You cannot use that potion right now."
                return False, message

            if not allowed:
                return False, "You cannot use that potion right now."

            await consume_command.callback(self, ctx, consume_key, target, extra=extra)
        finally:
            ctx.command = original_command

        if consume_key in {"reset", "candy", "highcandy"}:
            return True, "Use the confirmation prompt in this channel to finish consuming it."
        if consume_key == "petmindwipe":
            return True, "Pet Mind Wipe flow started in this channel."
        if consume_key == "tradein":
            return True, "Theme Trade-In Contract opened in this channel."
        return True, "Potion action invoked in this channel."

    @checks.has_char()
    @commands.command(aliases=["i", "inv"], brief=_("Show your gear items"))
    @locale_doc
    async def inventory(self, ctx):
        try:
            categories = await self._fetch_inventory_categories(ctx.author.id)
            if not categories:
                return await ctx.send(_("Your inventory is empty."))

            view = InventoryCategoryView(ctx, self, categories)
            view.message = await ctx.send(embed=view.build_embed(), view=view)

        except Exception as e:
            import traceback
            error_message = f"Error occurred: {e}\n"
            error_message += traceback.format_exc()
            await ctx.send("Inventory could not be loaded right now. Please try again shortly.")
            print(error_message)

    def lootembed(self, ctx, ret, currentpage, maxpage):
        result = discord.Embed(
            title=_("{user} has the following loot items.").format(user=ctx.disp),
            colour=discord.Colour.blurple(),
        )
        for item in ret:
            element = item.get("element", "Unknown")  # Accessing the "element" from the item data

            result.add_field(
                name=f"<:resetpotion: 1245034461960081409> - Reset Potion",  # Including element in the name of the item
                value=_("Amount: `{id}` Value is **{value}**").format(
                    id=ret[0]['resetpotion'], value=0
                ),
                inline=False,
            )

        return result

    async def _allocate_stat_points(self, user_id: int, stat_key: str, amount: int):
        columns = {"attack": "statatk", "defense": "statdef", "health": "stathp"}
        column = columns.get(stat_key)
        if column is None or amount <= 0:
            return False, "Invalid stat allocation.", None
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    'SELECT statpoints, statatk, statdef, stathp FROM profile WHERE "user"=$1 FOR UPDATE;',
                    user_id,
                )
                if not row:
                    return False, "Character data could not be found.", None
                if int(row["statpoints"]) < amount:
                    return False, "You no longer have enough unused stat points.", dict(row)
                snapshot = await conn.fetchrow(
                    f'UPDATE profile SET statpoints=statpoints-$1, "{column}"="{column}"+$1 '
                    'WHERE "user"=$2 RETURNING statpoints, statatk, statdef, stathp;',
                    amount,
                    user_id,
                )
        return (
            True,
            f"Allocated {amount} point(s) to {stat_key.title()}. You have {int(snapshot['statpoints'])} remaining.",
            dict(snapshot),
        )

    @checks.has_char()
    @commands.command(aliases=["sp"], brief=_("Show your gear items"))
    @locale_doc
    async def statpoints(self, ctx):
        # Fetch stat points and stats for the user
        query = 'SELECT "statpoints", "statatk", "statdef", "stathp" FROM profile WHERE "user" = $1;'
        result = await self.bot.pool.fetch(query, ctx.author.id)
        if not result:
            await ctx.send("No character data found.")
            return

        player_data = result[0]
        points = player_data["statpoints"]
        atk = player_data["statatk"]
        def_ = player_data["statdef"]
        hp = player_data["stathp"]

        view = StatPointsView(self, ctx, player_data)
        view.message = await ctx.send(embed=view.build_embed(), view=view)

    @checks.has_char()
    @user_cooldown(120)
    @commands.command(aliases=["spr"], brief=_("Show your gear items"))
    @locale_doc
    async def statpointsredeem(self, ctx, type: str, amount: int):
        # Validate type
        type = type.lower()  # Handle case insensitivity
        valid_types = {
            "def": "statdef",
            "defense": "statdef",
            "attack": "statatk",
            "atk": "statatk",
            "health": "stathp",
            "hp": "stathp",
        }

        if amount <= 0:
            await ctx.send(_("Amount must be greater than 0."))
            await self.bot.reset_cooldown(ctx)
            return

        if type not in valid_types:
            await ctx.send(
                _("Invalid type specified. Please use 'def', 'defense', 'attack', 'atk', 'health', or 'hp'."))
            return

        # Fetch current stat points
        query = 'SELECT "statpoints" FROM profile WHERE "user" = $1;'
        result = await self.bot.pool.fetch(query, ctx.author.id)
        if not result:
            await ctx.send(_("No character data found."))
            return

        player_data = result[0]
        points = player_data["statpoints"]

        # Check if user has enough points
        if points < amount:
            await ctx.send(_("You do not have enough stat points to redeem."))
            return

        if not await ctx.confirm(
                _("Are you sure you want to redeem {amount} {type} points?").format(amount=amount, type=type)):
            return await ctx.send(_("Redeeming cancelled."))

        # Calculate new stat points and update the profile
        new_stat_points = points - amount
        stat_column = valid_types[type]
        update_query = f'UPDATE profile SET "statpoints" = $1, "{stat_column}" = "{stat_column}" + $2 WHERE "user" = $3;'
        await self.bot.pool.execute(update_query, new_stat_points, amount, ctx.author.id)

        # Confirmation message
        await ctx.send(
            _(f"Successfully redeemed {amount} points to {type}. You now have {new_stat_points} stat points remaining."))

    @checks.has_char()
    @commands.command(aliases=["arm", "ar"], brief=_("Show your gear items"))
    @locale_doc
    async def armory(
            self,
            ctx,
            itemtype: str | None = "All",
            lowest: IntFromTo(0, 201) = 0,
            highest: IntFromTo(0, 201) = 201,
            *,
            search: str | None = None,
    ):
        _(
            """`[itemtype]` - The type of item to show; defaults to all items. Armor filters are `armor`, `helm`, `cuirass`, `greaves`, and `sabatons`
            `[lowest]` - The lower boundary of items to show; defaults to 0
            `[highest]` - The upper boundary of items to show; defaults to 101
            `[search]` - Optional weapon name search, e.g. `{prefix}armory all 0 201 dragon`. `*` and `?` work as wildcards (`*blade`, `fire*`)

            Show your gear items. Items that are in the market will not be shown.

            Gear items can be equipped, sold and given away, or upgraded and merged to make them stronger.
            You can gain gear items by completing adventures, opening crates, or having your pet hunt for them, if you are a ranger.

            To sell unused items for their value, use `{prefix}merch`. To put them up on the global player market, use `{prefix}sell`."""
        )


        if highest < lowest:
            return await ctx.send(
                _("Make sure that the `highest` value is greater than `lowest`.")
            )

        requested_key = (itemtype or "All").strip().lower()
        from classes.equipment.definitions import resolve_slot

        armor_slot = resolve_slot(requested_key)
        armor_only = requested_key == "armor" or armor_slot is not None
        if armor_only:
            itemtype = "Armor"
        elif requested_key == "2h":
            itemtype = "2h"
        elif requested_key == "1h":
            itemtype = "1h"
        else:
            itemtype = "All" if requested_key == "all" else requested_key.title()

        # Validate itemtype
        if itemtype not in {"2h", "1h", "Armor"}:
            if itemtype != "1h":
                itemtype_cls = ItemType.from_string(itemtype)
                if itemtype != "All" and itemtype_cls is None:
                    return await ctx.send(
                        _(
                            "Please select a valid item type or `all`, `armor`, `helm`, `cuirass`, `greaves`, `sabatons`, `1h`, `2h`. Available weapon types:"
                            " `{all_types}`"
                        ).format(all_types=", ".join([t.name for t in ALL_ITEM_TYPES]))
                    )

        # Perform the database query
        if itemtype == "Armor":
            ret = await self._fetch_armory_armor(ctx.author.id, lowest, highest)
            catalog = "armor"
            embed_title = _("{user}'s armor").format(user=ctx.disp)
        else:
            ret = await self._fetch_armory_weapons(ctx.author.id, itemtype, lowest, highest)
            catalog = "weapons"
            embed_title = None
            search = armory_clean_search(search) or None
            if search:
                ret = [item for item in ret if armory_name_matches(item, search)]
                if not ret:
                    return await ctx.send(
                        f"No weapons match `{search}`. Try fewer letters, or `*` as a wildcard.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

        if not ret:
            if armor_slot:
                from classes.equipment.definitions import SLOT_NOUN

                return await ctx.send(f"You have no {SLOT_NOUN[armor_slot].lower()} in that range.")
            return await ctx.send(_("Your inventory is empty."))

        # Split all items into pages of 5
        allitems = list(chunks(ret, 5))
        maxpage = len(allitems) - 1

        embeds = [
            self.invembed(
                ctx, chunk, idx, maxpage, title=embed_title,
                search=search if catalog == "weapons" else None,
            )
            for idx, chunk in enumerate(allitems)
        ]

        view = ArmoryPaginatorView(
            ctx=ctx,
            cog=self,
            pages=allitems,
            embeds=embeds,
            catalog=catalog,
            lowest=lowest,
            highest=highest,
            itemtype=itemtype if catalog == "weapons" else "All",
            armor_slot=armor_slot if catalog == "armor" else None,
            search=search if catalog == "weapons" else None,
        )
        await view.start()

    async def _fetch_armory_weapons(self, user_id: int, itemtype: str, lowest: int, highest: int):
        if itemtype == "All":
            ret = await self.bot.pool.fetch(
                "SELECT ai.*, i.equipped, i.locked "
                "FROM profile p "
                "JOIN allitems ai ON (p.user=ai.owner) "
                "JOIN inventory i ON (ai.id=i.item) "
                'WHERE p."user"=$1 AND ((ai."damage"+ai."armor" BETWEEN $2 AND $3) OR i."equipped") '
                'ORDER BY i."equipped" DESC, i.locked DESC, ai."damage"+ai."armor" DESC;',
                user_id,
                lowest,
                highest,
            )
        elif itemtype == "2h":
            twohand = "both"
            ret = await self.bot.pool.fetch(
                "SELECT ai.*, i.equipped, i.locked "
                "FROM profile p "
                "JOIN allitems ai ON (p.user=ai.owner) "
                "JOIN inventory i ON (ai.id=i.item) "
                'WHERE p."user"=$1 AND ((ai."damage"+ai."armor" BETWEEN $2 AND $3 AND ai."hand"=$4) '
                'OR i."equipped") '
                'ORDER BY i."equipped" DESC, i.locked DESC, ai."damage"+ai."armor" DESC;',
                user_id,
                lowest,
                highest,
                twohand,
            )
        elif itemtype == "1h":
            twohand = "both"
            ret = await self.bot.pool.fetch(
                "SELECT ai.*, i.equipped, i.locked "
                "FROM profile p "
                "JOIN allitems ai ON (p.user=ai.owner) "
                "JOIN inventory i ON (ai.id=i.item) "
                'WHERE p."user"=$1 AND ((ai."damage"+ai."armor" BETWEEN $2 AND $3 AND ai."hand"!=$4) '
                'OR i."equipped") '
                'ORDER BY i."equipped" DESC, i.locked DESC, ai."damage"+ai."armor" DESC;',
                user_id,
                lowest,
                highest,
                twohand,
            )
        else:
            # itemtype is some valid custom type
            ret = await self.bot.pool.fetch(
                "SELECT ai.*, i.equipped, i.locked "
                "FROM profile p "
                "JOIN allitems ai ON (p.user=ai.owner) "
                "JOIN inventory i ON (ai.id=i.item) "
                'WHERE p."user"=$1 AND ((ai."damage"+ai."armor" BETWEEN $2 AND $3 AND ai."type"=$4) '
                'OR i."equipped") '
                'ORDER BY i."equipped" DESC, i.locked DESC, ai."damage"+ai."armor" DESC;',
                user_id,
                lowest,
                highest,
                itemtype,
            )

        if not ret:
            return []
        ret = await self._apply_item_progression_to_items(user_id, ret)
        for item in ret:
            item["armory_kind"] = "weapon"
            item["armory_key"] = f"weapon:{item['id']}"
            item["sort_stat"] = float(
                self._effective_item_damage(item) + self._effective_item_armor(item)
            )
        return ret

    def lootembed(self, ctx, ret, currentpage, maxpage):
        result = discord.Embed(
            title=_("{user} has the following loot items.").format(user=ctx.disp),
            colour=discord.Colour.blurple(),
        )
        for item in ret:
            element = item.get("element", "Unknown")  # Accessing the "element" from the item data

            result.add_field(
                name=f"{item['name']}",  # Including element in the name of the item
                value=_("ID: {id} Value is **{value}**").format(
                    id=item["id"], value=item["value"]
                ),
                inline=False,
            )

        return result


    @checks.has_char()
    @commands.command(aliases=["loot"], brief=_("Show your loot items"))
    @locale_doc
    async def items(self, ctx):
        _(
            """Show your loot items.

            Loot items can be exchanged for money or XP, or sacrificed to your God to gain favor points.

            You can gain loot items by completing adventures. The higher the difficulty, the higher the chance to get loot.
            If you are a Ritualist, your loot chances are doubled. Check [our wiki](https://wiki.idlerpg.xyz/index.php?title=Loot#Probability) for the exact chances."""
        )
        ret = await self.bot.pool.fetch(
            'SELECT * FROM loot WHERE "user"=$1 ORDER BY "value" DESC, "id" DESC;',
            ctx.author.id,
        )
        if not ret:
            return await ctx.send(_("You do not have any loot at this moment."))
        allitems = list(chunks(ret, 7))
        maxpage = len(allitems) - 1
        embeds = [
            self.lootembed(ctx, chunk, idx, maxpage)
            for idx, chunk in enumerate(allitems)
        ]
        await self.bot.paginator.Paginator(extras=embeds).paginate(ctx)

    @checks.has_char()
    @user_cooldown(180, identifier="sacrificeexchange")
    @commands.command(aliases=["ex"], brief=_("Exchange your loot for money or XP"))
    @locale_doc
    async def exchange(self, ctx, *loot_ids: int):
        _(
            """`[loot_ids...]` - The loot IDs to exchange; defaults to all loot

            Exchange your loot for money or XP, the bot will let you choose.

            If you choose money, you will get the loots' combined value in cash. For XP, you will get 1/4th of the combined value in XP."""
        )
        if none_given := (len(loot_ids) == 0):
            value, count = await self.bot.pool.fetchval(
                'SELECT (SUM("value"), COUNT(*)) FROM loot WHERE "user"=$1',
                ctx.author.id,
            )
            if count == 0:
                await self.bot.reset_cooldown(ctx)
                return await ctx.send(_("You don't have any loot."))
        else:
            value, count = await self.bot.pool.fetchval(
                'SELECT (SUM("value"), COUNT("value")) FROM loot WHERE "id"=ANY($1)'
                ' AND "user"=$2;',
                loot_ids,
                ctx.author.id,
            )
            if not count:
                await self.bot.reset_cooldown(ctx)
                return await ctx.send(
                    _("You don't own any loot items with the IDs: {itemids}").format(
                        itemids=", ".join([str(loot_id) for loot_id in loot_ids])
                    )
                )

        value = int(value)
        reward = await self.bot.paginator.Choose(
            title=_(f"Select a reward for the {count} items"),
            placeholder=_("Select a reward"),
            footer=_("Do you want favor? {prefix}sacrifice instead").format(
                prefix=ctx.clean_prefix
            ),
            return_index=True,
            entries=[f"**${value}**", _("**{value} XP**").format(value=value // 4)],
            choices=[f"${value}", _("{value} XP").format(value=value // 4)],
        ).paginate(ctx)
        reward = ["money", "xp"][reward]
        if reward == "xp":
            old_level = rpgtools.xptolevel(ctx.character_data["xp"])
            value = value // 4

        async with self.bot.pool.acquire() as conn:
            if none_given:
                await conn.execute('DELETE FROM loot WHERE "user"=$1;', ctx.author.id)
            else:
                await conn.execute(
                    'DELETE FROM loot WHERE "id"=ANY($1) AND "user"=$2;',
                    loot_ids,
                    ctx.author.id,
                )
            await conn.execute(
                f'UPDATE profile SET "{reward}"="{reward}"+$1 WHERE "user"=$2;',
                value,
                ctx.author.id,
            )
            await self.bot.log_transaction(
                ctx,
                from_=1,
                to=ctx.author.id,
                subject="exchange",
                data={"Reward": reward, "Amount": value},
                conn=conn,
            )
        if none_given:
            text = _(
                "You received **{reward}** when exchanging all of your loot."
            ).format(reward=f"${value}" if reward == "money" else f"{value} XP")
        else:
            text = _(
                "You received **{reward}** when exchanging loot item(s) `{loot_ids}`. "
            ).format(
                reward=f"${value}" if reward == "money" else f"{value} XP",
                loot_ids=", ".join([str(lootid) for lootid in loot_ids]),
            )
        additional = _("Skipped `{amount}` because they did not belong to you.").format(
            amount=len(loot_ids) - count
        )
        # if len(loot_ids) > count else ""

        await ctx.send(text + (additional if len(loot_ids) > count else ""))

        if reward == "xp":
            new_level = int(rpgtools.xptolevel(ctx.character_data["xp"] + value))
            if old_level != new_level:
                await self.bot.process_levelup(ctx, new_level, old_level)

        await self.bot.reset_cooldown(ctx)

    @user_cooldown(180)
    @checks.has_char()
    @commands.command(aliases=["use"], brief=_("Equip an item"))
    @locale_doc
    async def equip(self, ctx, itemid: int):
        _(
            """`<itemid>` - The ID of the item to equip

            Equip an item by its ID, you can find the item IDs in your inventory.

            Each item has an assigned hand slot,
              "any" meaning that the item can go in either hand,
              "both" meaning it takes both hands,
              "left" and "right" should be clear.

            You cannot equip two items that use the same hand, or a second item if the one your have equipped is two-handed."""
        )
        async with self.bot.pool.acquire() as conn:
            item = await conn.fetchrow(
                'SELECT ai.* FROM inventory i JOIN allitems ai ON (i."item"=ai."id")'
                ' WHERE ai."owner"=$1 and ai."id"=$2;',
                ctx.author.id,
                itemid,
            )
            if not item:
                await self.bot.reset_cooldown(ctx)
                return await ctx.send(
                    _("You don't own an item with the ID `{itemid}`.").format(
                        itemid=itemid
                    )
                )

            olditems = await conn.fetch(
                "SELECT ai.* FROM profile p JOIN allitems ai ON (p.user=ai.owner) JOIN"
                " inventory i ON (ai.id=i.item) WHERE i.equipped IS TRUE AND"
                " p.user=$1;",
                ctx.author.id,
            )
            put_off = []
            if olditems:
                num_any = sum(1 for i in olditems if i["hand"] == "any")
                if len(olditems) == 1 and olditems[0]["hand"] == "both":
                    await conn.execute(
                        'UPDATE inventory SET "equipped"=False WHERE "item"=$1;',
                        olditems[0]["id"],
                    )
                    put_off = [olditems[0]["id"]]
                elif item["hand"] == "both":
                    all_ids = [i["id"] for i in olditems]
                    await conn.execute(
                        'UPDATE inventory SET "equipped"=False WHERE "item"=ANY($1);',
                        all_ids,
                    )
                    put_off = all_ids
                else:
                    if len(olditems) < 2:
                        if (
                                item["hand"] != "any"
                                and olditems[0]["hand"] == item["hand"]
                        ):
                            await conn.execute(
                                'UPDATE inventory SET "equipped"=False WHERE'
                                ' "item"=$1;',
                                olditems[0]["id"],
                            )
                            put_off = [olditems[0]["id"]]
                    elif (
                            item["hand"] == "left" or item["hand"] == "right"
                    ) and num_any < 2:
                        item_to_remove = [
                            i for i in olditems if i["hand"] == item["hand"]
                        ]
                        if not item_to_remove:
                            item_to_remove = [i for i in olditems if i["hand"] == "any"]
                        item_to_remove = item_to_remove[0]["id"]
                        await conn.execute(
                            'UPDATE inventory SET "equipped"=False WHERE "item"=$1;',
                            item_to_remove,
                        )
                        put_off = [item_to_remove]
                    else:
                        item_to_remove = await self.bot.paginator.Choose(
                            title=_("Select an item to unequip"),
                            return_index=True,
                            entries=[
                                f"{i['name']}, {i['type']}, {i['damage'] + i['armor']}"
                                for i in olditems
                            ],
                            choices=[i["name"] for i in olditems],
                        ).paginate(ctx)
                        item_to_remove = olditems[item_to_remove]["id"]
                        await conn.execute(
                            'UPDATE inventory SET "equipped"=False WHERE "item"=$1;',
                            item_to_remove,
                        )
                        put_off = [item_to_remove]
            await conn.execute(
                'UPDATE inventory SET "equipped"=True WHERE "item"=$1;', itemid
            )
        await self.bot.reset_cooldown(ctx)
        if put_off:
            await ctx.send(
                _(
                    "Successfully equipped item `{itemid}` and put off item(s)"
                    " {olditems}."
                ).format(
                    olditems=", ".join(f"`{i}`" for i in put_off), itemid=item["id"]
                )
            )
        else:
            await ctx.send(
                _("Successfully equipped item `{itemid}`.").format(itemid=itemid)
            )

    @commands.group(name="preset", aliases=["loadout", "loadouts"], invoke_without_command=True)
    async def preset_cmd(self, ctx):
        """
        Base command group for preset operations.
        Usage:
          $preset create <preset_name> [items|all]
          $preset use <preset_name> [items|all]
          $preset list
          $preset delete <preset_name>
        """
        view = await PresetManagerView.create(self, ctx)
        view.message = await ctx.send(embed=view.build_embed(), view=view)

    @preset_cmd.command(name="create")
    async def preset_create(self, ctx, preset_id: str, mode: str = "items"):
        """
        Creates or overwrites a preset using your currently equipped items.
        Optional mode:
          - items (default): only equipment from inventory
          - all: equipment + current amulet state + worn armor ($gear)
        Enforces a per-user preset limit: MAX_PRESETS (6), more for donator tiers.
        Usage:
            $preset create raid_loadout
            $preset create raid_loadout all
        """
        include_amulet = self._preset_amulet_mode_enabled(mode)
        if include_amulet is None:
            return await ctx.send(
                "Invalid mode. Use `items` (default) or `all`."
            )

        async with self.bot.pool.acquire() as conn:
            # 1) Grab currently equipped items
            rows = await conn.fetch(
                """
                SELECT i.item
                  FROM profile p
                  JOIN allitems ai ON (p.user = ai.owner)
                  JOIN inventory i ON (ai.id = i.item)
                 WHERE i.equipped = TRUE
                   AND p.user = $1
                """,
                ctx.author.id
            )

            item_ids = [r["item"] for r in rows]

            equipped_amulet_id = None
            if include_amulet:
                equipped_amulet_id = await conn.fetchval(
                    """
                    SELECT id
                      FROM amulets
                     WHERE user_id = $1
                       AND equipped = TRUE;
                    """,
                    ctx.author.id,
                )

            armor_ids: list[int] = []
            if include_amulet and self._armory_open():
                armor_ids = [int(piece["id"]) for piece in (await fetch_loadout(conn, ctx.author.id)).values()]

            if not item_ids and not include_amulet:
                return await ctx.send("You have no currently equipped items to save.")
            if not item_ids and include_amulet and equipped_amulet_id is None and not armor_ids:
                return await ctx.send(
                    "You have no currently equipped items, armor, or amulet to save."
                )

            if include_amulet:
                if equipped_amulet_id is None:
                    item_ids.append(self._preset_amulet_none_marker())
                else:
                    item_ids.append(
                        self._preset_amulet_id_to_marker(equipped_amulet_id)
                    )

            # 2) Check how many presets the user currently has
            preset_count = await conn.fetchval(
                """
                SELECT COUNT(*) 
                  FROM presets
                 WHERE user_id = $1
                """,
                ctx.author.id
            )

            # 3) See if this preset already exists (overwrite scenario)
            existing_preset = await conn.fetchrow(
                """
                SELECT preset_id
                  FROM presets
                 WHERE user_id = $1
                   AND preset_id = $2
                """,
                ctx.author.id,
                preset_id
            )

            # If user is at max and we are not overwriting an existing preset, block
            preset_limit = await self.get_preset_limit(conn, ctx.author.id)
            if preset_count >= preset_limit and not existing_preset:
                return await ctx.send(
                    f"You already have {preset_count}/{preset_limit} presets. Please delete one first or use the same name to overwrite."
                )

            # 4) Insert or update the preset in the DB
            await conn.execute(
                """
                INSERT INTO presets (user_id, preset_id, item_ids, gear_ids)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, preset_id)
                DO UPDATE SET item_ids = EXCLUDED.item_ids, gear_ids = EXCLUDED.gear_ids;
                """,
                ctx.author.id,
                preset_id,
                item_ids,
                armor_ids,
            )

        saved_item_ids = [i for i in item_ids if not self._is_preset_amulet_marker(i)]
        saved_items_text = ", ".join(map(str, saved_item_ids)) if saved_item_ids else "(none)"

        if include_amulet:
            amulet_text = str(equipped_amulet_id) if equipped_amulet_id is not None else "none"
            armor_text = ""
            if self._armory_open():
                armor_text = f" | armor: {', '.join(map(str, armor_ids)) if armor_ids else '(none)'}"
            await ctx.send(
                f"Preset **{preset_id}** saved with item IDs: {saved_items_text} | amulet: {amulet_text}"
                f"{armor_text}"
            )
        else:
            await ctx.send(
                f"Preset **{preset_id}** saved with these equipped item IDs: {saved_items_text}"
            )

    @preset_cmd.command(name="use")
    async def preset_use(self, ctx, preset_id: str, mode: str = "items"):
        """
        Equips all items saved in the specified preset.
        Optional mode:
          - items (default): only equipment from inventory
          - all: equipment + amulet state (if preset has it)
        Usage: $preset use sword_shield
        Usage: $preset use sword_shield all
        """
        apply_amulet = self._preset_amulet_mode_enabled(mode)
        if apply_amulet is None:
            return await ctx.send("Invalid mode. Use `items` (default) or `all`.")

        # 1) Fetch preset
        async with self.bot.pool.acquire() as conn:
            sanitize_result = await self.sanitize_presets_for_user(
                ctx.author.id,
                preset_id=preset_id,
                conn=conn,
            )
            # Get the preset
            record = await conn.fetchrow(
                """
                SELECT item_ids, gear_ids
                  FROM presets
                 WHERE user_id = $1
                   AND preset_id = $2
                """,
                ctx.author.id,
                preset_id
            )
            if not record:
                if preset_id in sanitize_result["deleted"]:
                    return await ctx.send(
                        f"Preset **{preset_id}** was removed because it no longer had any valid saved items."
                    )
                return await ctx.send(f"You have no preset **{preset_id}** defined.")

            raw_ids = record["item_ids"] or []
            item_ids, preset_has_amulet_state, preset_amulet_id = (
                self._split_preset_saved_ids(raw_ids)
            )
            armor_ids = [int(armor_id) for armor_id in (record["gear_ids"] or [])]
            apply_armor = bool(apply_amulet and armor_ids and self._armory_open())

            if not item_ids and not preset_has_amulet_state and not armor_ids:
                return await ctx.send(f"Preset **{preset_id}** has no items stored.")
            if not item_ids and (preset_has_amulet_state or armor_ids) and not apply_amulet:
                return await ctx.send(
                    f"Preset **{preset_id}** has no weapon items. Use `all` mode to apply its amulet/armor."
                )

            # 2) Get currently equipped items to unequip them later
            equipped = []
            if item_ids:
                equipped = await conn.fetch(
                    """
                    SELECT ai.id, ai.type
                      FROM allitems ai
                      JOIN inventory i ON (ai.id = i.item)
                     WHERE i.equipped IS TRUE
                       AND ai.owner = $1;
                    """,
                    ctx.author.id
                )

            # 3) Check ownership of new items
            owned_items = {}
            if item_ids:
                owned_rows = await conn.fetch(
                    """
                    SELECT i.item, ai.type
                      FROM inventory i
                      JOIN allitems ai ON (i.item = ai.id)
                     WHERE ai.owner = $1
                       AND i.item = ANY($2::bigint[]);
                    """,
                    ctx.author.id,
                    item_ids
                )
                owned_items = {r["item"]: r["type"] for r in owned_rows}
                missing = set(item_ids) - set(owned_items.keys())
                if missing:
                    return await ctx.send(
                        f"You no longer own these item(s): {', '.join(map(str, missing))}"
                    )

            preset_amulet = None
            if apply_amulet and preset_has_amulet_state and preset_amulet_id is not None:
                preset_amulet = await conn.fetchrow(
                    """
                    SELECT id, type, tier
                      FROM amulets
                     WHERE id = $1
                       AND user_id = $2;
                    """,
                    preset_amulet_id,
                    ctx.author.id,
                )
                if not preset_amulet:
                    return await ctx.send(
                        f"You no longer own saved amulet `{preset_amulet_id}` for preset **{preset_id}**."
                    )

            # 4) Begin transaction
            async with conn.transaction():
                # 5) Unequip currently equipped items
                if item_ids:
                    for item in equipped:
                        await conn.execute(
                            """
                            UPDATE inventory
                               SET equipped = FALSE
                             WHERE item = $1;
                            """,
                            item["id"]
                        )

                # 6) Equip new items
                if item_ids:
                    for item_id in item_ids:
                        item_type = owned_items[item_id]
                        # First ensure no other item of same type is equipped
                        await conn.execute(
                            """
                            UPDATE inventory
                               SET equipped = FALSE
                             WHERE item IN (
                                 SELECT i.item
                                   FROM inventory i
                                   JOIN allitems ai ON (i.item = ai.id)
                                  WHERE ai.owner = $1
                                    AND ai.type = $2
                                    AND i.equipped = TRUE
                             );
                            """,
                            ctx.author.id,
                            item_type
                        )
                        # Then equip the new item
                        await conn.execute(
                            """
                            UPDATE inventory
                               SET equipped = TRUE
                             WHERE item = $1;
                            """,
                            item_id
                        )

                if apply_amulet and preset_has_amulet_state:
                    await conn.execute(
                        """
                        UPDATE amulets
                           SET equipped = FALSE
                         WHERE user_id = $1
                           AND equipped = TRUE;
                        """,
                        ctx.author.id,
                    )
                    if preset_amulet_id is not None:
                        await conn.execute(
                            """
                            UPDATE amulets
                               SET equipped = TRUE
                             WHERE id = $1
                               AND user_id = $2;
                            """,
                            preset_amulet_id,
                            ctx.author.id,
                        )

                worn_armor: list[str] = []
                skipped_armor: list[str] = []
                if apply_armor:
                    await unequip_item(conn, ctx.author.id)
                    for armor_id in armor_ids:
                        status, piece = await equip_item(conn, ctx.author.id, armor_id)
                        if status == "equipped":
                            worn_armor.append(f"- {piece['name']} ({piece['slot']})")
                        else:
                            skipped_armor.append(f"`{armor_id}` ({status})")

        # 7) Send success message with item details
        item_details = []
        for item_id in item_ids:
            item = await self.bot.pool.fetchrow(
                "SELECT name, type FROM allitems WHERE id = $1", item_id
            )
            if item:
                item_details.append(f"- {item['name']} ({item['type']})")

        if apply_amulet and preset_has_amulet_state:
            if preset_amulet_id is None:
                item_details.append("- Amulet: none (unequipped)")
            elif preset_amulet:
                item_details.append(
                    f"- Amulet: Tier {preset_amulet['tier']} {preset_amulet['type'].upper()} (ID {preset_amulet['id']})"
                )
        elif apply_amulet and not preset_has_amulet_state:
            item_details.append("- Amulet: unchanged (not stored in this preset)")
        elif not apply_amulet and preset_has_amulet_state:
            item_details.append("- Amulet state is saved in this preset (use `all` mode to apply)")

        if apply_armor:
            item_details.extend(worn_armor)
            if skipped_armor:
                item_details.append(f"- Armor skipped: {', '.join(skipped_armor)}")
        elif armor_ids and not apply_amulet and self._armory_open():
            item_details.append("- Armor is saved in this preset (use `all` mode to apply)")

        if not item_details:
            item_details.append("- Nothing changed.")

        await ctx.send(
            f"✅ **Equipped preset {preset_id}:**\n" + "\n".join(item_details)[:1900]
        )

    @preset_cmd.command(name="list")
    async def preset_list(self, ctx):
        """
        Lists all of your saved presets.
        Usage: $preset list
        """
        async with self.bot.pool.acquire() as conn:
            await self.sanitize_presets_for_user(ctx.author.id, conn=conn)
            rows = await conn.fetch(
                """
                SELECT preset_id, item_ids, gear_ids
                  FROM presets
                 WHERE user_id = $1
                 ORDER BY preset_id
                """,
                ctx.author.id
            )

        if not rows:
            return await ctx.send("You have no presets saved.")

        lines = []
        for r in rows:
            pid = r["preset_id"]
            raw_items = r["item_ids"] or []
            item_ids, preset_has_amulet_state, preset_amulet_id = (
                self._split_preset_saved_ids(raw_items)
            )

            items_str = ", ".join(map(str, item_ids)) if item_ids else "(none)"
            if not preset_has_amulet_state:
                amulet_str = "not saved"
            elif preset_amulet_id is None:
                amulet_str = "none"
            else:
                amulet_str = str(preset_amulet_id)

            line = f"**Preset {pid}:** items={items_str} | amulet={amulet_str}"
            if self._armory_open() and r["gear_ids"]:
                line += f" | armor={', '.join(map(str, r['gear_ids']))}"
            lines.append(line)

        await ctx.send("\n".join(lines))

    @preset_cmd.command(name="delete", aliases=["remove"])
    async def preset_delete(self, ctx, preset_id: str):
        """
        Deletes a preset from your list.
        Usage: $preset delete sword_shield
        """
        async with self.bot.pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM presets
                      WHERE user_id = $1
                        AND preset_id = $2
                """,
                ctx.author.id,
                preset_id
            )

        if "DELETE 0" in result:
            return await ctx.send(f"No preset **{preset_id}** existed.")
        else:
            await ctx.send(f"Preset **{preset_id}** has been deleted.")

    async def unequip_everything(self, user_id: int) -> dict:
        """Take off every worn weapon, shield, amulet, and armor piece.

        One transaction, so it is all or nothing. Pets are left alone.
        Returns {"weapons": n, "amulets": n, "armor": n}.
        """
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                weapons = await conn.fetch(
                    """
                    UPDATE inventory AS i
                       SET "equipped" = FALSE
                      FROM allitems AS ai
                     WHERE i."item" = ai."id"
                       AND ai."owner" = $1
                       AND i."equipped" = TRUE
                    RETURNING i."item"
                    """,
                    int(user_id),
                )
                amulets = await conn.fetch(
                    """
                    UPDATE amulets
                       SET equipped = FALSE
                     WHERE user_id = $1
                       AND equipped = TRUE
                    RETURNING id
                    """,
                    int(user_id),
                )
                armor = 0
                if self._armory_open():
                    from classes.equipment.repository import unequip_item

                    status, removed = await unequip_item(conn, int(user_id), None)
                    if status == "removed" and removed:
                        armor = len(removed) if isinstance(removed, list) else 1
        return {"weapons": len(weapons), "amulets": len(amulets), "armor": armor}

    @staticmethod
    def unequip_everything_text(result: dict) -> str:
        weapons = int(result.get("weapons") or 0)
        amulets = int(result.get("amulets") or 0)
        armor = int(result.get("armor") or 0)
        if not weapons and not amulets and not armor:
            return "You are not wearing anything to take off."
        parts = []
        if weapons:
            parts.append(f"{weapons} weapon{'s' if weapons != 1 else ''}/shield{'s' if weapons != 1 else ''}")
        if amulets:
            parts.append(f"{amulets} amulet{'s' if amulets != 1 else ''}")
        if armor:
            parts.append(f"{armor} armor piece{'s' if armor != 1 else ''}")
        listed = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f" and {parts[-1]}"
        return f"🧺 Unequipped {listed}. Use a loadout to gear up again."

    @checks.has_char()
    @commands.command(
        name="unequipall",
        aliases=["unequip_all", "stripgear"],
        brief=_("Take off every worn weapon, shield, amulet, and armor piece"),
    )
    @locale_doc
    async def unequipall(self, ctx):
        _(
            """Take off everything you are wearing at once: weapons, shields, amulets, and armor from `{prefix}gear`.

            Pets stay equipped. Use `{prefix}loadout` to put a saved set back on.
            This is also the **Unequip All** button in `{prefix}loadout`."""
        )
        result = await self.unequip_everything(ctx.author.id)
        await ctx.send(self.unequip_everything_text(result))

    @checks.has_char()
    @commands.command(brief=_("Unequip an item"))
    @locale_doc
    async def unequip(self, ctx, itemid: int):
        _(
            """`<itemid>` - The ID of the item to unequip

            Unequip one of your equipped items. This has no benefit whatsoever."""
        )
        async with self.bot.pool.acquire() as conn:
            item = await conn.fetchrow(
                'SELECT * FROM inventory i JOIN allitems ai ON (i."item"=ai."id") WHERE'
                ' ai."owner"=$1 and ai."id"=$2;',
                ctx.author.id,
                itemid,
            )
            if not item:
                return await ctx.send(
                    _("You don't own an item with the ID `{itemid}`.").format(
                        itemid=itemid
                    )
                )
            if not item["equipped"]:
                return await ctx.send(_("You don't have this item equipped."))
            await conn.execute(
                'UPDATE inventory SET "equipped"=False WHERE "item"=$1;', itemid
            )
        await ctx.send(
            _("Successfully unequipped item `{itemid}`.").format(itemid=itemid)
        )

    @checks.has_char()
    @user_cooldown(3600)
    @commands.command(brief=_("Merge two items to make a stronger one"))
    @locale_doc
    async def merge(self, ctx, firstitemid: int, seconditemid: int):
        _(
            """`<firstitemid>` - The ID of the first item
            `<seconditemid>` - The ID of the second item

            Merges two items to a better one.

            ⚠ The first item will be upgraded by +1, the second item will be destroyed.

            The two items must be of the same item type and within a 5 stat range of each other.
            For example, if the first item is a 23 damage Scythe, the second item must be a Scythe with damage 18 to 28.

            One handed weapons can be merged up to 41, two handed items up to 82

            (This command has a cooldown of 1 hour.)"""
        )
        if firstitemid == seconditemid:
            await self.bot.reset_cooldown(ctx)
            return await ctx.send(_("Good luck with that."))
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                item = await conn.fetchrow(
                    'SELECT * FROM allitems WHERE "id"=$1 AND "owner"=$2;',
                    firstitemid,
                    ctx.author.id,
                )
                item2 = await conn.fetchrow(
                    'SELECT * FROM allitems WHERE "id"=$1 AND "owner"=$2;',
                    seconditemid,
                    ctx.author.id,
                )
                if not item or not item2:
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(_("You don't own both of these items."))
                if item["type"] != item2["type"]:
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(
                        _(
                            "The items are of unequal type. You may only merge a sword with"
                            " a sword or a shield with a shield."
                        )
                    )
                stat = "damage" if item["type"] != "Shield" else "armor"
                min_ = item[stat] - 5
                main = item[stat]
                main2 = item2[stat]
                max_ = item[stat] + 5
                main_hand = item["hand"]
                if (main > 60 and main_hand != "both") or (
                        main > 122 and main_hand == "both"
                ):
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(
                        _("This item is already on the maximum upgrade level.")
                    )
                if not min_ <= main2 <= max_:
                    await self.bot.reset_cooldown(ctx)
                    return await ctx.send(
                        _(
                            "The second item's stat must be in the range of `{min_}` to"
                            " `{max_}` to upgrade an item with the stat of `{stat}`."
                        ).format(min_=min_, max_=max_, stat=main)
                    )
                await conn.execute(
                    f'UPDATE allitems SET "{stat}"="{stat}"+1 WHERE "id"=$1;', firstitemid
                )
                await conn.execute('DELETE FROM inventory WHERE "item"=$1;', seconditemid)
                await conn.execute('DELETE FROM allitems WHERE "id"=$1;', seconditemid)
                await self.sanitize_presets_for_user(ctx.author.id, conn=conn)
        await ctx.send(
            _(
                "The {stat} of your **{item}** is now **{newstat}**. The other item was"
                " destroyed."
            ).format(
                stat=stat, item=item["name"], newstat=main + 1
            )
        )
    @checks.has_char()
    @user_cooldown(3600)
    @commands.command(aliases=["upgrade"], brief=_("Upgrade an item"))
    @locale_doc
    async def upgradeweapon(self, ctx, itemid: int):
        _(
            """`<itemid>` - The ID of the item to upgrade

            Upgrades an item's stat by 1.
            The price to upgrade an item is 250 times its current stat. For example, upgrading a 15 damage sword will cost $3,750.

            One handed weapons can be upgraded up to 41, two handed items up to 82.

            (This command has a cooldown of 1 hour.)"""
        )
        async with self.bot.pool.acquire() as conn:
            item = await conn.fetchrow(
                'SELECT * FROM allitems WHERE "id"=$1 AND "owner"=$2;',
                itemid,
                ctx.author.id,
            )
            if not item:
                await self.bot.reset_cooldown(ctx)
                return await ctx.send(
                    _("You don't own an item with the ID `{itemid}`.").format(
                        itemid=itemid
                    )
                )
            if item["type"] != "Shield":
                stattoupgrade = "damage"
                pricetopay = int(item["damage"] * 1500)
            elif item["type"] == "Shield":
                stattoupgrade = "armor"
                pricetopay = int(item["armor"] * 1500)
            stat = int(item[stattoupgrade])
            hand = item["hand"]
            if (stat > 60 and hand != "both") or (stat > 122 and hand == "both"):
                await self.bot.reset_cooldown(ctx)
                return await ctx.send(
                    _("Your weapon already reached the maximum upgrade level.")
                )

        if not await ctx.confirm(
                _(
                    "Are you sure you want to upgrade this item: {item}? It will cost"
                    " **${pricetopay}**."
                ).format(
                    item=item["name"], pricetopay=pricetopay
                )
        ):
            return await ctx.send(_("Weapon upgrade cancelled."))
        if not await checks.has_money(self.bot, ctx.author.id, pricetopay):
            await self.bot.reset_cooldown(ctx)
            return await ctx.send(
                _(
                    "You are too poor to upgrade this item. The upgrade costs"
                    " **${pricetopay}**, but you only have **${money}**."
                ).format(
                    pricetopay=pricetopay, money=ctx.character_data["money"]
                )
            )
        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                f'UPDATE allitems SET {stattoupgrade}={stattoupgrade}+1 WHERE "id"=$1;',
                itemid,
            )
            await conn.execute(
                'UPDATE profile SET "money"="money"-$1 WHERE "user"=$2;',
                pricetopay,
                ctx.author.id,
            )
            await self.bot.log_transaction(
                ctx,
                from_=ctx.author.id,
                to=2,
                subject="Upgrade",
                data={"Gold": pricetopay},
                conn=conn,
            )
        await ctx.send(
            _(
                "The {stat} of your **{item}** is now **{newstat}**. **${pricetopay}**"
                " has been taken off your balance."
            ).format(
                stat=stattoupgrade,
                item=item["name"],
                newstat=int(item[stattoupgrade]) + 1,
                pricetopay=pricetopay,
            )
        )

    @checks.has_char()
    @commands.command(brief=_("Give someone money"))
    @locale_doc
    async def give(
            self, ctx, money, other: MemberWithCharacter
    ):
        _(
            """`<money>` - The amount of money to give to the other person, cannot exceed 100,000,000
            `[other]` - The person to give the money to

            Gift money! It will be removed from you and added to the other person."""
        )

        if money == "all":
            money = int(ctx.character_data["money"])

        else:
            try:
                money = int(money)
            except Exception as e:
                return await ctx.send("You used a malformed argument!")
        if money < 1:
            return await ctx.send("The supplied number must be greater than 0.")

        if other == ctx.author:
            return await ctx.send(_("No cheating!"))
        elif other == ctx.me:
            return await ctx.send(
                _("For me? I'm flattered, but I can't accept this...")
            )
        if ctx.character_data["money"] < money:
            return await ctx.send(_("You are too poor."))
        class _TooPoor(Exception):
            pass

        try:
            # Debit, credit and the transactions row are one transaction: if any
            # of them fails, the gold is rolled back.
            async with self.bot.pool.acquire() as conn:
                async with conn.transaction():
                    authormoney = await self.bot.apply_money(
                        conn, "profile", ctx.author.id, -money, "give", "give"
                    )
                    if authormoney < 0:
                        raise _TooPoor()
                    othermoney = await self.bot.apply_money(
                        conn, "profile", other.id, money, "give", "give"
                    )
                    # ctx=None so a failed insert raises (and rolls back) instead
                    # of being sent to the channel and swallowed.
                    await self.bot.log_transaction(
                        None,
                        from_=ctx.author,
                        to=other,
                        subject="give money",
                        data={"Gold": money},
                        conn=conn,
                        command_name="give",
                    )
        except _TooPoor:
            return await ctx.send(_("You are too poor."))
        await ctx.send(
            _(
                "Success!\n{other} now has **${othermoney}**, you now have"
                " **${authormoney}**."
            ).format(
                other=other.mention, othermoney=othermoney, authormoney=authormoney
            )
        )
        ai_cog = self.bot.get_cog("AIPlayer")
        if ai_cog is not None:
            ai_cog.start_gift_received(
                recipient_id=other.id,
                sender=ctx.author,
                gift={"kind": "money", "amount": int(money)},
                public_channel=ctx.channel,
            )

    @checks.has_char()
    @commands.command(brief=_("Rename your character"))
    @locale_doc
    async def rename(self, ctx, *, name: str = None):
        _(
            """`[name]` - The name to use; if not given, this will be interactive

            Renames your character. The name must be from 3 to 20 characters long."""
        )
        if not name:
            await ctx.send(
                _(
                    "What shall your character's name be? (Minimum 3 Characters,"
                    " Maximum 20)"
                )
            )

            def mycheck(amsg):
                return amsg.author == ctx.author

            try:
                name = await self.bot.wait_for("message", timeout=60, check=mycheck)
            except asyncio.TimeoutError:
                return await ctx.send(_("Timeout expired. Retry!"))
            name = name.content
        if len(name) > 2 and len(name) < 21:
            if "`" in name:
                return await ctx.send(
                    _(
                        "Illegal character (`) found in the name. Please try again and"
                        " choose another name."
                    )
                )
            await self.bot.pool.execute(
                'UPDATE profile SET "name"=$1 WHERE "user"=$2;', name, ctx.author.id
            )
            await ctx.send(_("Character name updated."))
        elif len(name) < 3:
            await ctx.send(_("Character names must be at least 3 characters!"))
        elif len(name) > 20:
            await ctx.send(_("Character names mustn't exceed 20 characters!"))

    @checks.has_char()
    @commands.command(aliases=["rm", "del"], brief=_("Delete your character"))
    @locale_doc
    async def delete(self, ctx):
        _(
            """Deletes your character. There is no way to get your character data back after deletion.

            Deleting your character also removes:
              - Your guild if you own one
              - Your alliance's city ownership
              - Your marriage and children"""
        )
        try:
            if not await ctx.confirm(
                    _(
                        "Are you absolutely sure you want to delete your character? React in"
                        " the next 30 seconds to confirm.\n**This cannot be undone.**"
                    )
            ):
                return await ctx.send(_("Cancelled deletion of your character."))
            async with self.bot.pool.acquire() as conn:
                g = await conn.fetchval(
                    'DELETE FROM guild WHERE "leader"=$1 RETURNING "id";', ctx.author.id
                )
                if g:
                    await conn.execute(
                        'UPDATE profile SET "guildrank"=$1, "guild"=$2 WHERE "guild"=$3;',
                        "Member",
                        0,
                        g,
                    )
                    await conn.execute('UPDATE city SET "owner"=1 WHERE "owner"=$1;', g)
                if partner := ctx.character_data["marriage"]:
                    await conn.execute(
                        'UPDATE profile SET "marriage"=$1 WHERE "user"=$2;',
                        0,
                        partner,
                    )
                await conn.execute(
                    'UPDATE children SET "mother"=$1, "father"=0 WHERE ("father"=$1 AND'
                    ' "mother"=$2) OR ("father"=$2 AND "mother"=$1);',
                    partner,
                    ctx.author.id,
                )
                await self.bot.delete_profile(ctx.author.id, conn=conn)
            await self.bot.delete_adventure(ctx.author)
            await ctx.send(
                _("Successfully deleted your character. Sorry to see you go :frowning:")
            )
        except Exception as e:
            await ctx.send(e)


    @checks.has_char()
    @commands.command(aliases=["color"], brief=_("Update your profile color"))
    @locale_doc
    async def colour(self, ctx, *, colour: str):
        _(
            """`<color>` - The color to use, see below for allowed format

            Sets your profile text colour. The format may be #RGB, #RRGGBB, CSS3 defaults like "cyan", a rgb(r, g, b) tuple or a rgba(r, g, b, a) tuple

            A tuple is a data type consisting of multiple parts. To make a tuple for this command, seperate your values with a comma, and surround them with parantheses.
            Here is an example of a tuple with four values: `(128,256,0,0.5)`

            This will change the text color in `{prefix}profile` and the embed color in `{prefix}profile2`."""
        )
        try:
            rgba = colors.parse(colour)
        except ValueError:
            return await ctx.send(
                _(
                    "Format for colour is `#RGB`, `#RRGGBB`, a colour code like `cyan`"
                    " or rgb/rgba values like (255, 255, 255, 0.5)."
                )
            )
        await self.bot.pool.execute(
            'UPDATE profile SET "colour"=$1 WHERE "user"=$2;',
            (rgba.red, rgba.green, rgba.blue, rgba.alpha),
            ctx.author.id,
        )
        await ctx.send(
            _("Successfully set your profile colour to `{colour}`.").format(
                colour=colour
            )
        )

    @checks.has_char()
    @commands.command(brief=_("Claim your profile badges"))
    @locale_doc
    async def claimbadges(self, ctx: Context) -> None:
        _(
            """Claim all badges for your profile based on your roles. This command can only be used in the support server."""
        )
        if not ctx.guild or ctx.guild.id != self.bot.config.game.support_server_id:
            await ctx.send(_("This command can only be used in the support server."))
            return

        roles = {
            "Contributor": Badge.CONTRIBUTOR,
            "Designer": Badge.DESIGNER,
            "Developer": Badge.DEVELOPER,
            "Game Designer": Badge.GAME_DESIGNER,
            "Game Masters": Badge.GAME_MASTER,
            "Support Team": Badge.SUPPORT,
            "Betasquad": Badge.TESTER,
            "Veterans": Badge.VETERAN,
        }

        badges = None

        for role in ctx.author.roles:
            if (badge := roles.get(role.name)) is not None:
                if badges is None:
                    badges = badge
                else:
                    badges |= badge

        if badges is not None:
            await self.bot.pool.execute(
                'UPDATE profile SET "badges"=$1 WHERE "user"=$2;',
                badges.to_db(),
                ctx.author.id,
            )

        await ctx.send(_("Successfully updated your badges."))

    @commands.command(brief=_("Opt out of API data visibility"))
    @locale_doc
    async def optoutapi(self, ctx):
        _(
            """Opt out of API data visibility.
            
            This will hide your user ID in API responses by replacing it with 0.
            Your profile will also return "404 Not Found" when accessed directly via API.
            This helps protect your privacy while still allowing you to play normally."""
        )
        
        # Check if user already opted out
        async with self.bot.pool.acquire() as conn:
            existing = await conn.fetchval(
                "SELECT userid FROM optout WHERE userid = $1",
                ctx.author.id
            )
            
            if existing:
                return await ctx.send(
                    _("You are already opted out of API data visibility! Use `{prefix}optin` to opt back in.").format(prefix=ctx.prefix)
                )
            
            # Add user to optout table
            await conn.execute(
                "INSERT INTO optout (userid) VALUES ($1)",
                ctx.author.id
            )
        
        await ctx.send(
            _("✅ **Privacy Protection Enabled!**\n\n"
              "Your user ID will now be replaced with `0` in all API responses to protect your privacy.\n"
              "Your profile will return `404 Not Found` when accessed directly via the API.\n\n"
              "You can still play the game normally - this only affects API data visibility.\n"
              "Use `{prefix}optinapi` if you want to opt back in later.").format(prefix=ctx.prefix)
        )

    @commands.command(brief=_("Opt back into API data visibility"))
    @locale_doc
    async def optinapi(self, ctx):
        _(
            """Opt back into API data visibility.
            
            This will restore your user ID visibility in API responses.
            Your profile will be accessible again via direct API calls."""
        )
        
        # Check if user is actually opted out
        async with self.bot.pool.acquire() as conn:
            existing = await conn.fetchval(
                "SELECT userid FROM optout WHERE userid = $1",
                ctx.author.id
            )
            
            if not existing:
                return await ctx.send(
                    _("You are not currently opted out! Your data is already visible in the API.\nUse `{prefix}optout` to enable privacy protection.").format(prefix=ctx.prefix)
                )
            
            # Remove user from optout table
            await conn.execute(
                "DELETE FROM optout WHERE userid = $1",
                ctx.author.id
            )
        
        await ctx.send(
            _("✅ **Privacy Protection Disabled!**\n\n"
              "Your user ID will now be visible again in API responses.\n"
              "Your profile can be accessed directly via the API.\n\n"
              "Use `{prefix}optoutapi` if you want to enable privacy protection again.").format(prefix=ctx.prefix)
        )


async def setup(bot):
    await bot.add_cog(Profile(bot))
