"""$raidbattle solo: the same 1v1 raidbattle, with every pet left out."""
from __future__ import annotations

import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

try:  # Optional name generator the bot imports; not needed here.
    import fantasy_names  # noqa: F401
except ImportError:
    sys.modules["fantasy_names"] = types.ModuleType("fantasy_names")

from discord.ext import commands

from cogs.battles import Battles


class WiringTests(unittest.TestCase):
    def test_solo_is_a_subcommand_of_raidbattle(self):
        self.assertIsInstance(Battles.raidbattle, commands.Group)
        self.assertTrue(Battles.raidbattle.invoke_without_command)
        solo = Battles.raidbattle.get_command("solo")
        self.assertIs(Battles.raidbattle_solo, solo)
        self.assertEqual("raidbattle solo", solo.qualified_name)  # its own cooldown key
        self.assertIn("nopets", solo.aliases)


class FakeBattle:
    def __init__(self):
        self.config = {"allow_pets": True, "pets_continue_battle": True}

    async def start_battle(self):
        pass

    async def is_battle_over(self):
        return True

    async def end_battle(self):
        return None  # a tie keeps the test short


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def run_one(self, solo):
        battle = FakeBattle()
        cog = Battles.__new__(Battles)
        cog.bot = SimpleNamespace(
            pool=SimpleNamespace(execute=AsyncMock(), acquire=None),
            reset_cooldown=AsyncMock(),
            get_cog=lambda name: None,
        )
        cog.battle_factory = SimpleNamespace(create_battle=AsyncMock(return_value=battle))
        cog._guard_battle_context = lambda ctx: ctx
        cog._send_with_retry = AsyncMock(return_value=object())
        cog._progress_custom_quest_source = AsyncMock()

        class Conn:
            execute = AsyncMock()

        class Acquire:
            async def __aenter__(self):
                return Conn()

            async def __aexit__(self, *exc):
                return False

        cog.bot.pool.acquire = lambda: Acquire()

        author = SimpleNamespace(id=1, mention="@a")
        enemy = SimpleNamespace(id=2, mention="@b")
        ctx = SimpleNamespace(author=author, character_data={"money": 100, "xp": 0}, channel=None)

        import cogs.battles as mod

        class InstantView:
            def __init__(self, future, *args, **kwargs):
                future.set_result(enemy)

        original_view = mod.SingleJoinView
        mod.SingleJoinView = InstantView
        try:
            await cog._run_raidbattle(ctx, 0, None, solo=solo)
        finally:
            mod.SingleJoinView = original_view
        return cog.battle_factory.create_battle.await_args, battle, cog._send_with_retry.await_args_list

    async def test_solo_turns_pets_off(self):
        call, battle, sent = await self.run_one(solo=True)
        self.assertEqual("raid", call.args[0])
        self.assertIs(False, call.kwargs["allow_pets"])
        self.assertFalse(battle.config["allow_pets"])
        self.assertFalse(battle.config["pets_continue_battle"])
        self.assertIn("solo raidbattle", sent[0].kwargs["content"])

    async def test_normal_raidbattle_unchanged(self):
        call, battle, sent = await self.run_one(solo=False)
        self.assertNotIn("allow_pets", call.kwargs)
        self.assertTrue(battle.config["allow_pets"])
        self.assertNotIn("solo", sent[0].kwargs["content"])


if __name__ == "__main__":
    unittest.main()
