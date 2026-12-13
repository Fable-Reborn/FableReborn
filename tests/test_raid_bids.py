"""Raid crate bids always scale, and only accepted bids restart the clock."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

import discord

# The raid cog imports packages a dev machine may lack, so run its real bid code from source.
RAID_SOURCE = (Path(__file__).resolve().parents[1] / "cogs/raid/__init__.py").read_text(encoding="utf-8")
RAID_TREE = ast.parse(RAID_SOURCE)


def load(node, **names):
    exec(compile(ast.Module([node], []), "cogs/raid/__init__.py", "exec"), names)
    return names[node.name]


minimum_raid_bid = load(
    next(n for n in RAID_TREE.body if getattr(n, "name", "") == "minimum_raid_bid"), RAID_BID_MIN_RAISE=10
)
BID_CHECKS = [
    n for n in ast.walk(RAID_TREE)
    if isinstance(n, ast.FunctionDef) and n.name == "check" and "minimum_raid_bid" in ast.unparse(n)
]


class RaidBidTests(unittest.TestCase):
    def test_scales_from_the_first_bid(self):
        self.assertEqual(1, minimum_raid_bid(0))
        self.assertEqual(11, minimum_raid_bid(1))
        self.assertEqual(60, minimum_raid_bid(50))
        self.assertEqual(109, minimum_raid_bid(99))

    def test_ten_percent_from_100_up_is_unchanged(self):
        for top in (100, 105, 250, 12345, 1_000_000):
            self.assertEqual(top * 11 // 10, minimum_raid_bid(top))

    def test_both_auctions_refuse_one_dollar_raises(self):
        self.assertEqual(2, len(BID_CHECKS))
        alice, bob = discord.Object(1), discord.Object(2)
        channel = SimpleNamespace(id=9)
        for node in BID_CHECKS:
            def accepts(top, author, content):
                check = load(
                    node,
                    minimum_raid_bid=minimum_raid_bid,
                    highest_bid=top,
                    raid_channel=channel,
                    ctx=SimpleNamespace(channel=channel),
                    self=SimpleNamespace(raid={(alice, "user"): {}, (bob, "user"): {}}),
                )
                return check(SimpleNamespace(author=author, content=content, channel=channel))

            self.assertTrue(accepts([0, 0], alice, "1"))
            for bad in ("0", "-5", "abc", ""):
                self.assertFalse(accepts([0, 0], alice, bad))
            self.assertFalse(accepts([1, 1], bob, "2"))
            self.assertTrue(accepts([1, 1], bob, "11"))
            self.assertFalse(accepts([1, 50], alice, "500"))  # no outbidding yourself
            self.assertFalse(accepts([1, 1000], bob, "1099"))
            self.assertTrue(accepts([1, 1000], bob, "1100"))
            self.assertFalse(accepts([1, 1], discord.Object(3), "500"))  # not in the raid

    def test_only_accepted_bids_restart_the_clock(self):
        self.assertNotIn('wait_for("message", timeout=60, check=check)', RAID_SOURCE)
        self.assertEqual(4, RAID_SOURCE.count("bid_deadline = loop.time() + RAID_BID_SECONDS"))


if __name__ == "__main__":
    unittest.main()
