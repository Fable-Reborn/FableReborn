"""Snowflakes from the rest of the game while the Christmas event runs.

A small nudge for playing normally, not a farm: every source pays a little. PvE, the tower and the
ice dragon together stop at DAILY_CAP snowflakes per player per UTC day. Adventures pay outside the
cap (see award_adventure): their time already grows with the level. The cap is kept in the database, so restarts
and several bot processes can't get around it. Only paid while the Wintersday flag is on
(`$gmevent christmas on`).

    Adventure       5 per adventure level (a level 30 adventure: 150), not capped
    PvE battle win  10
    Tower floor     30 per floor cleared
    Ice dragon      a fifth of the stage's old snowflake reward, to every party member
"""

import logging
import time
from datetime import datetime, timezone

import discord
from discord.ext import commands

from . import common, store

log = logging.getLogger(__name__)

DAILY_CAP = 300
ADVENTURE_PER_LEVEL = 5
PVE_WIN = 10
TOWER_FLOOR = 30
DRAGON_STAGES = {
    "Frostbite Wyrm": 35,
    "Corrupted Ice Dragon": 60,
    "Permafrost": 120,
    "Deathwing": 180,
    "The Abyssal Maw": 300,
}
DRAGON_DEFAULT = 35
DRAGON_REPEAT_SECONDS = 120  # one dragon kill can be reported by two code paths: pay it once


def _today():
    return datetime.now(timezone.utc).date()


def adventure_snowflakes(level: int) -> int:
    return max(0, int(level)) * ADVENTURE_PER_LEVEL


def dragon_snowflakes(stage_name: str) -> int:
    for name, amount in DRAGON_STAGES.items():
        if name.lower() in str(stage_name).lower():
            return amount
    return DRAGON_DEFAULT


class ChristmasActivity(commands.Cog):
    ADVENTURE_PER_LEVEL = ADVENTURE_PER_LEVEL

    def __init__(self, bot):
        self.bot = bot
        self.recent_dragon: dict = {}  # user_id -> when their last dragon kill was paid

    def enabled(self) -> bool:
        if common.TEST_MODE:
            return False  # test mode grants nothing
        flags = getattr(self.bot, "event_flags", None) or {}
        return bool(flags.get("wintersday", False))

    async def award(self, user_id: int, amount: int, conn=None) -> int:
        """Pays up to `amount` snowflakes, within today's cap. Returns what was paid (0 if none).
        Pass `conn` to pay inside the caller's transaction (it becomes a savepoint)."""
        if amount <= 0 or not self.enabled():
            return 0
        pool = getattr(self.bot, "pool", None)
        if conn is None and pool is None:
            return 0
        try:
            if conn is not None:
                return await self._award(conn, user_id, amount)
            async with pool.acquire() as own:
                return await self._award(own, user_id, amount)
        except store.NoCharacter:
            return 0
        except Exception:
            log.exception("Christmas activity: snowflake award failed for %s", user_id)
            return 0

    async def _award(self, conn, user_id: int, amount: int) -> int:
        day = _today()
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO christmas_activity (user_id, day, amount) VALUES ($1, $2, 0) ON CONFLICT DO NOTHING;",
                user_id, day,
            )
            earned = await conn.fetchval(
                "SELECT amount FROM christmas_activity WHERE user_id = $1 AND day = $2 FOR UPDATE;", user_id, day
            )
            pay = min(amount, DAILY_CAP - (earned or 0))
            if pay <= 0:
                return 0
            done = await conn.execute(
                'UPDATE profile SET snowflakes = COALESCE(snowflakes, 0) + $1 WHERE "user" = $2;', pay, user_id
            )
            if str(done).endswith(" 0"):
                raise store.NoCharacter()
            await conn.execute(
                "UPDATE christmas_activity SET amount = amount + $1 WHERE user_id = $2 AND day = $3;", pay, user_id, day
            )
        return pay

    async def award_adventure(self, user_id: int, level: int, conn=None) -> int:
        """Pays for a finished adventure: ADVENTURE_PER_LEVEL per level, outside the daily cap and
        not counted toward it. Adventure time grows with the level (level N takes N hours before
        speed-ups), so the pay per hour is the same at every level. Returns what was paid."""
        amount = adventure_snowflakes(level)
        if amount <= 0 or not self.enabled():
            return 0
        pool = getattr(self.bot, "pool", None)
        if conn is None and pool is None:
            return 0
        query = 'UPDATE profile SET snowflakes = COALESCE(snowflakes, 0) + $1 WHERE "user" = $2;'
        try:
            if conn is not None:
                async with conn.transaction():  # a savepoint inside the adventure's own transaction
                    done = await conn.execute(query, amount, user_id)
            else:
                async with pool.acquire() as own:
                    done = await own.execute(query, amount, user_id)
        except Exception:
            log.exception("Christmas activity: adventure snowflakes failed for %s", user_id)
            return 0
        return 0 if str(done).endswith(" 0") else amount

    async def earned_today(self, user_id: int) -> int:
        pool = getattr(self.bot, "pool", None)
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT amount FROM christmas_activity WHERE user_id = $1 AND day = $2;", user_id, _today()
            ) or 0

    async def _note(self, ctx, user_id: int, paid: int, what: str) -> None:
        if not paid or ctx is None:
            return
        earned = await self.earned_today(user_id)
        capped = " Daily event cap reached." if earned >= DAILY_CAP else ""
        try:
            await ctx.send(f"❄️ <@{user_id}> +**{paid}** snowflakes for {what} ({earned}/{DAILY_CAP} today).{capped}",
                           allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.warning("Christmas activity: could not send the snowflake note", exc_info=True)

    async def _safe(self, ctx, user_id: int, amount: int, what: str) -> None:
        await self._note(ctx, user_id, await self.award(user_id, amount), what)

    # ---- listeners ---------------------------------------------------------

    @commands.Cog.listener()
    async def on_PVE_completion(self, ctx, success, *args):
        if success and self.enabled():
            await self._safe(ctx, ctx.author.id, PVE_WIN, "the PvE win")

    @commands.Cog.listener()
    async def on_battletower_completion(self, ctx, success, *args):
        if success and self.enabled():
            await self._safe(ctx, ctx.author.id, TOWER_FLOOR, "clearing a tower floor")

    @commands.Cog.listener()
    async def on_icedragon_victory(self, ctx, party_members, stage_name, dragon_level=None):
        if not self.enabled():
            return
        amount = dragon_snowflakes(stage_name)
        now = time.monotonic()
        lines = []
        for member in party_members:
            if now - self.recent_dragon.get(member.id, -1e9) < DRAGON_REPEAT_SECONDS:
                continue
            self.recent_dragon[member.id] = now
            paid = await self.award(member.id, amount)
            if paid:
                lines.append(f"<@{member.id}> +**{paid}**")
        if lines:
            try:
                await ctx.send(f"❄️ Christmas snowflakes for slaying the dragon: {', '.join(lines)}",
                               allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                log.warning("Christmas activity: could not send the dragon note", exc_info=True)
