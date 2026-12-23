"""A tower fight must never leave its player marked as "already in a battle"."""
from __future__ import annotations

import sys
import types
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:  # Optional name generator the bot imports; not needed here.
    import fantasy_names  # noqa: F401
except ImportError:
    sys.modules["fantasy_names"] = types.ModuleType("fantasy_names")

import discord

from cogs.battles import Battles

USER = 42


def forbidden():
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions")


class FlagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        class Conn:
            async def fetchval(self, query, *args):
                return 1

            async def fetchrow(self, query, *args):
                return {
                    "level": 1, "prestige": 0, "ironman_level": 0,
                    "ironman_best": 0, "ironman_prestige": 0, "bossrush_prestige": 0,
                }

            execute = AsyncMock()

        @asynccontextmanager
        async def acquire():
            yield Conn()

        cog = self.cog = Battles.__new__(Battles)
        cog.bot = SimpleNamespace(pool=SimpleNamespace(acquire=acquire), reset_cooldown=AsyncMock())
        cog.fighting_players = {}
        cog.levels = {"1": {}}
        cog.display_dialogue = AsyncMock()
        cog._tower_floor_elements = AsyncMock(return_value=None)
        cog._apply_tower_floor_element = lambda data, level, elements: data
        cog.get_corrupted_floors = lambda: {}
        cog.show_floor_ghosts = AsyncMock()
        cog._bt_challenge_prestige_available = AsyncMock(return_value=True)
        cog.battle_factory = SimpleNamespace(create_battle=AsyncMock(side_effect=forbidden()))
        self.ctx = SimpleNamespace(author=SimpleNamespace(id=USER, mention="@p"), send=AsyncMock())

    async def test_flag_clears_when_the_channel_refuses_every_message(self):
        async def start(*args, **kwargs):
            self.assertTrue(await self.cog.is_player_in_fight(USER))
            self.ctx._battle_original_send.side_effect = forbidden()
            raise forbidden()

        self.cog.battle_factory.create_battle = start
        with patch("builtins.print"), self.assertRaises(discord.Forbidden):
            await Battles.fight.callback(self.cog, self.ctx)
        self.assertEqual({}, self.cog.fighting_players)
        self.cog.bot.reset_cooldown.assert_awaited_once()

    async def test_flag_clears_after_an_ordinary_error(self):
        with patch("builtins.print"):
            await Battles.fight.callback(self.cog, self.ctx)
        self.assertEqual({}, self.cog.fighting_players)

    async def test_refused_commands_leave_the_running_fight_marked(self):
        await self.cog.add_player_to_fight(USER)
        for command in (Battles.fight, Battles.ironman, Battles.bossrush):
            await command.callback(self.cog, self.ctx)
            self.assertIn("already in a battle", self.ctx._battle_original_send.await_args.args[0])
            self.assertTrue(await self.cog.is_player_in_fight(USER), command.name)


if __name__ == "__main__":
    unittest.main()
