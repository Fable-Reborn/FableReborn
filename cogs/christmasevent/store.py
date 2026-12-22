"""Database side of the Christmas event: real reward grants and saved progress.

Rewards
    grant(conn, user_id, kind, amount) adds one reward inside the caller's transaction:
    snowflakes and crates are profile columns, Pet XP Potions go to user_consumables (the same way
    the premium shop stores them). Event-only rewards (coal, ornaments, Krampus shards) are not
    here: they live in the event's own saved state.

Saved progress
    christmas_calendar_claims  one row per claimed day. The primary key is (user_id, day), so a day
                               can never be claimed, or paid out, twice. Day 0 is the full-calendar bonus.
                               `extra` is the surprise that came with the gift (golden or coal).
    christmas_coal             each player's coal, for the shop's coal exchange.
    christmas_activity         snowflakes each player earned from other activities per day (for the daily cap).
    christmas_devoted_claims   the bonus crate each devoted player picked after the finale (one per player).
    christmas_elfhunt          each player's Elf Hunt board, picks and totals, saved as JSON.
    christmas_elfhunt_prizes   the prize each Elf Hunt top-10 player picked (one per player).
    christmas_event_state      one row per shared module (Krampus), saved as JSON.
"""

import datetime
import json
import logging
import random
from pathlib import Path

log = logging.getLogger(__name__)

# Reward kind -> profile column. Only these fixed names are ever put into SQL.
CRATE_COLUMNS = {
    "crate:common": "crates_common",
    "crate:uncommon": "crates_uncommon",
    "crate:rare": "crates_rare",
    "crate:magic": "crates_magic",
    "crate:legendary": "crates_legendary",
    "crate:divine": "crates_divine",
    "crate:fortune": "crates_fortune",
    "crate:mystery": "crates_mystery",
}
CONSUMABLES = {"pet_xp_potion": "pet_xp_potion"}
GRANTABLE = ("snowflakes", *CRATE_COLUMNS, *CONSUMABLES)  # plus "egg:<monster name>"
MONSTERS_FILE = Path(__file__).resolve().parents[2] / "monsters.json"
EGG_HATCH_HOURS = 36  # the same wait as a GM-given egg

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS christmas_calendar_claims (
        user_id BIGINT NOT NULL,
        day SMALLINT NOT NULL,
        choice SMALLINT NOT NULL DEFAULT 0,
        source TEXT NOT NULL DEFAULT 'player',
        claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (user_id, day)
    );
    """,
    """
    ALTER TABLE christmas_calendar_claims ADD COLUMN IF NOT EXISTS extra TEXT;
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_coal (
        user_id BIGINT PRIMARY KEY,
        coal INTEGER NOT NULL DEFAULT 0 CHECK (coal >= 0),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_activity (
        user_id BIGINT NOT NULL,
        day DATE NOT NULL,
        amount INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_devoted_claims (
        user_id BIGINT PRIMARY KEY,
        reward TEXT NOT NULL,
        claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_elfhunt (
        user_id BIGINT PRIMARY KEY,
        data JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_elfhunt_prizes (
        user_id BIGINT PRIMARY KEY,
        place INTEGER NOT NULL,
        choice TEXT NOT NULL,
        claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS christmas_event_state (
        key TEXT PRIMARY KEY,
        data JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
)


class NoCharacter(Exception):
    """The player has no profile row, so there is nowhere to put their rewards."""


NO_CHARACTER = "You need a character to join the Christmas event. Create one first, then come back!"


async def create_tables(pool) -> None:
    async with pool.acquire() as conn:
        for sql in TABLES:
            await conn.execute(sql)


async def has_character(conn, user_id: int) -> bool:
    return await conn.fetchval('SELECT 1 FROM profile WHERE "user" = $1;', user_id) is not None


async def grant(conn, user_id: int, kind: str, amount: int) -> None:
    """Adds one reward. Call inside a transaction; raises NoCharacter if the player has no profile."""
    if amount <= 0:
        return
    if kind == "snowflakes":
        done = await conn.execute(
            'UPDATE profile SET snowflakes = COALESCE(snowflakes, 0) + $1 WHERE "user" = $2;', amount, user_id
        )
    elif kind in CRATE_COLUMNS:
        column = CRATE_COLUMNS[kind]
        done = await conn.execute(
            f'UPDATE profile SET "{column}" = COALESCE("{column}", 0) + $1 WHERE "user" = $2;', amount, user_id
        )
    elif kind.startswith("egg:"):
        if not await has_character(conn, user_id):
            raise NoCharacter()
        monster = find_monster(kind.split(":", 1)[1])
        for _ in range(amount):
            await give_egg(conn, user_id, monster)
        return
    elif kind in CONSUMABLES:
        if not await has_character(conn, user_id):
            raise NoCharacter()
        ctype = CONSUMABLES[kind]
        row_id = await conn.fetchval(
            "SELECT id FROM user_consumables WHERE user_id = $1 AND consumable_type = $2 LIMIT 1;", user_id, ctype
        )
        if row_id is not None:
            await conn.execute("UPDATE user_consumables SET quantity = quantity + $1 WHERE id = $2;", amount, row_id)
        else:
            await conn.execute(
                "INSERT INTO user_consumables (user_id, consumable_type, quantity) VALUES ($1, $2, $3);",
                user_id,
                ctype,
                amount,
            )
        return
    else:
        raise ValueError(f"Not a grantable reward: {kind}")
    if str(done).endswith(" 0"):
        raise NoCharacter()


def find_monster(name: str) -> dict:
    """The monsters.json entry with this exact name. Raises ValueError if there is none."""
    with open(MONSTERS_FILE, encoding="utf-8") as handle:
        levels = json.load(handle)
    for monsters in levels.values():
        for monster in monsters:
            if monster.get("name") == name:
                return monster
    raise ValueError(f"No monster called {name!r} in monsters.json")


def roll_iv(rng=random) -> tuple:
    """(IV %, hp IV, attack IV, defense IV), rolled the same way as a GM-given egg (100% = 200 points)."""
    roll = rng.uniform(10, 1000)
    if roll < 20:
        iv = rng.uniform(90, 100)
    elif roll < 70:
        iv = rng.uniform(80, 90)
    elif roll < 150:
        iv = rng.uniform(70, 80)
    elif roll < 350:
        iv = rng.uniform(60, 70)
    elif roll < 700:
        iv = rng.uniform(50, 60)
    else:
        iv = rng.uniform(30, 50)
    points = round(iv / 100 * 200)
    weights = [rng.random() + 1e-9 for _ in range(3)]
    split = [int(points * w / sum(weights)) for w in weights]
    split[split.index(max(split))] += points - sum(split)
    return (iv, *split)


async def give_egg(conn, user_id: int, monster: dict) -> None:
    """Adds an egg that hatches in EGG_HATCH_HOURS, with adult stats plus a rolled IV."""
    iv, hp_iv, attack_iv, defense_iv = roll_iv()
    await conn.execute(
        """
        INSERT INTO monster_eggs (
            user_id, egg_type, hp, attack, defense, element, url, hatch_time,
            "IV", hp_iv, attack_iv, defense_iv
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12);
        """,
        user_id,
        monster["name"],
        int(monster["hp"]) + hp_iv,
        int(monster["attack"]) + attack_iv,
        int(monster["defense"]) + defense_iv,
        monster["element"],
        monster["url"],
        datetime.datetime.utcnow() + datetime.timedelta(hours=EGG_HATCH_HOURS),
        iv,
        hp_iv,
        attack_iv,
        defense_iv,
    )


async def grant_all(conn, user_id: int, rewards) -> None:
    for kind, amount in rewards:
        await grant(conn, user_id, kind, amount)


# ---- saved state --------------------------------------------------------------


async def load_claims(pool) -> list:
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id, day, choice, extra FROM christmas_calendar_claims;")


async def load_coal(pool) -> list:
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id, coal FROM christmas_coal WHERE coal > 0;")


async def add_coal(conn, user_id: int, amount: int) -> int:
    """Adds coal (inside the caller's transaction). Returns the new balance."""
    return await conn.fetchval(
        "INSERT INTO christmas_coal (user_id, coal) VALUES ($1, $2) "
        "ON CONFLICT (user_id) DO UPDATE SET coal = christmas_coal.coal + EXCLUDED.coal, updated_at = NOW() "
        "RETURNING coal;",
        user_id,
        amount,
    )


async def spend_coal(conn, user_id: int, amount: int):
    """Takes coal if the player has enough (inside the caller's transaction). Returns the new
    balance, or None if they don't have that much."""
    return await conn.fetchval(
        "UPDATE christmas_coal SET coal = coal - $1, updated_at = NOW() WHERE user_id = $2 AND coal >= $1 RETURNING coal;",
        amount,
        user_id,
    )


async def load_state(pool, key: str):
    async with pool.acquire() as conn:
        raw = await conn.fetchval("SELECT data FROM christmas_event_state WHERE key = $1;", key)
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


async def save_state(pool, key: str, data: dict) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO christmas_event_state (key, data, updated_at) VALUES ($1, $2::jsonb, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW();",
            key,
            json.dumps(data),
        )


async def load_devoted_claims(pool) -> dict:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, reward FROM christmas_devoted_claims;")
    return {row["user_id"]: row["reward"] for row in rows}


async def claim_devoted(conn, user_id: int, reward: str) -> bool:
    """Records the devoted crate pick and grants it, inside the caller's transaction.
    False if the player already picked one."""
    done = await conn.fetchval(
        "INSERT INTO christmas_devoted_claims (user_id, reward) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING user_id;",
        user_id,
        reward,
    )
    if done is None:
        return False
    await grant(conn, user_id, reward, 1)
    return True


async def load_elfhunt_prizes(pool) -> dict:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, choice FROM christmas_elfhunt_prizes;")
    return {row["user_id"]: row["choice"] for row in rows}


async def claim_elfhunt_prize(conn, user_id: int, place: int, choice: str, rewards) -> bool:
    """Records an Elf Hunt prize pick and grants it, inside the caller's transaction.
    False if the player already picked one."""
    done = await conn.fetchval(
        "INSERT INTO christmas_elfhunt_prizes (user_id, place, choice) VALUES ($1, $2, $3) "
        "ON CONFLICT DO NOTHING RETURNING user_id;",
        user_id, place, choice,
    )
    if done is None:
        return False
    await grant_all(conn, user_id, rewards)
    return True


async def load_hunters(pool) -> list:
    async with pool.acquire() as conn:
        return await conn.fetch("SELECT user_id, data FROM christmas_elfhunt;")


async def save_hunter(conn, user_id: int, data: dict) -> None:
    """Saves a player's Elf Hunt state, inside the caller's transaction."""
    await conn.execute(
        "INSERT INTO christmas_elfhunt (user_id, data, updated_at) VALUES ($1, $2::jsonb, NOW()) "
        "ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW();",
        user_id,
        json.dumps(data),
    )
