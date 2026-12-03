"""Legendary Hero perks reach the linked alt: sync order and wiring (the SQL needs a real Postgres)."""
from __future__ import annotations

import sys
import types
import unittest
from contextlib import asynccontextmanager

try:  # Optional name generator the bot imports; not needed here.
    import fantasy_names  # noqa: F401
except ImportError:
    sys.modules["fantasy_names"] = types.ModuleType("fantasy_names")

from classes import alt_tiers


class FakeConn:
    def __init__(self):
        self.calls = []
        self.in_transaction = False

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        yield
        self.in_transaction = False

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql.strip().split()[0], self.in_transaction))

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, self.in_transaction))
        self.assertTier(args)
        if sql is alt_tiers.REVOKE_SQL:
            return [{"user": 7}]
        if sql is alt_tiers.GRANT_SQL:
            return [{"user": 8}, {"user": 9}]
        raise AssertionError(sql)

    @staticmethod
    def assertTier(args):
        assert args == (4,), args


class FakePool:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_revokes_then_grants_under_one_lock(self):
        conn = FakeConn()
        granted, revoked = await alt_tiers.sync_alt_tiers(FakePool(conn))
        self.assertEqual(([8, 9], [7]), (granted, revoked))
        kinds = [c[1] if c[0] == "execute" else c[1] for c in conn.calls]
        self.assertEqual("CREATE", kinds[0])
        self.assertEqual(("execute", "SELECT", True), conn.calls[1])  # advisory lock inside the transaction
        self.assertIs(alt_tiers.REVOKE_SQL, conn.calls[2][1])
        self.assertIs(alt_tiers.GRANT_SQL, conn.calls[3][1])
        self.assertTrue(all(c[2] for c in conn.calls[1:]))

    def test_only_legendary_is_shared(self):
        self.assertEqual(4, alt_tiers.LEGENDARY)
        self.assertIn('COALESCE(m."tier", 0) >= $1', alt_tiers.GRANT_SQL)
        # Revoke only undoes our own grant, never a tier something else set since.
        self.assertIn('COALESCE(p."tier", 0) = $1', alt_tiers.REVOKE_SQL)


class RefreshMainsTests(unittest.IsolatedAsyncioTestCase):
    async def test_role_only_legendary_mains_are_found_and_saved(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        async def fetch(sql, *args):
            assert args == (4,)
            return [{"main": 1}, {"main": 2}, {"main": 3}]

        tiers = {1: 4, 2: 2}

        async def effective(user_id, *, sync_profile=False):
            assert sync_profile is True  # saves the role tier, like a donor command
            if user_id == 3:
                raise RuntimeError("discord down")
            return tiers[user_id]

        bot = SimpleNamespace(pool=SimpleNamespace(fetch=fetch), get_effective_donator_tier=AsyncMock(side_effect=effective))
        self.assertEqual([1], await alt_tiers.refresh_main_tiers(bot))
        self.assertEqual(3, bot.get_effective_donator_tier.await_count)


class WiringTests(unittest.TestCase):
    def test_alt_cog_runs_the_sync_hourly(self):
        import cogs.alt as alt

        self.assertEqual(1, alt.Alt.legendary_alt_sync.hours)

    def test_gm_can_check_one_link(self):
        import cogs.alt as alt

        self.assertEqual("perks", alt.Alt.alt_perks.name)
        self.assertTrue(alt.Alt.alt_perks.hidden)


class RoleSyncKeepsGrantTests(unittest.IsolatedAsyncioTestCase):
    """The 5-minute role sync in patreonstuff used to wipe a borrowed Legendary back to 0."""

    async def run_sync(self, members, tiers, grants):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import cogs.patreonstuff as ps

        updates, remembered = [], []

        class Conn:
            async def fetch(self, sql, *args):
                assert "alt_tier_grants" in sql
                return [{"alt": a} for a in grants]

            async def fetchrow(self, sql, user_id):
                return {"tier": tiers[user_id]} if user_id in tiers else None

            async def execute(self, sql, *args):
                if "alt_tier_grants" in sql:
                    remembered.append(args)
                elif "UPDATE profile" in sql:
                    updates.append((args[1], args[0]))

        @asynccontextmanager
        async def acquire():
            yield Conn()

        roles = {10: SimpleNamespace(id=10)}

        async def fetch_members(limit=None):
            for m in members:
                yield m

        guild = SimpleNamespace(get_role=roles.get, fetch_members=fetch_members)
        cog = ps.PatreonStuff.__new__(ps.PatreonStuff)
        cog.bot = SimpleNamespace(
            get_guild=lambda gid: guild,
            pool=SimpleNamespace(acquire=acquire),
            get_effective_donator_tier=AsyncMock(return_value=0),
        )
        cog.guild_id = 1
        cog.EXCLUDED_USER_IDS = set()
        cog.ROLE_TIER_MAPPING = {10: 2}
        await ps.PatreonStuff.periodic_tier_assignment.coro(cog)
        return updates, remembered

    async def test_borrowing_alt_keeps_legendary(self):
        from types import SimpleNamespace

        alt = SimpleNamespace(id=5, roles=[])
        updates, remembered = await self.run_sync([alt], {5: 4}, grants=[5])
        self.assertEqual([], updates)
        self.assertEqual([(5, 0)], remembered)

    async def test_alt_with_own_role_remembers_it(self):
        from types import SimpleNamespace

        alt = SimpleNamespace(id=5, roles=[SimpleNamespace(id=10)])
        updates, remembered = await self.run_sync([alt], {5: 4}, grants=[5])
        self.assertEqual([], updates)
        self.assertEqual([(5, 2)], remembered)

    async def test_everyone_else_still_follows_their_roles(self):
        from types import SimpleNamespace

        lapsed = SimpleNamespace(id=6, roles=[])
        updates, remembered = await self.run_sync([lapsed], {6: 4}, grants=[5])
        self.assertEqual([(6, 0)], updates)
        self.assertEqual([], remembered)


if __name__ == "__main__":
    unittest.main()
