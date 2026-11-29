"""
The IdleRPG Discord Bot
Copyright (C) 2018-2021 Diniboy and Gelbpunkt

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
import datetime
import json
import logging
import os
import sys
import time
import traceback

from decimal import Decimal

import aiohttp
import asyncpg
import discord
import fantasy_names as fn

from discord import AllowedMentions
from discord.ext import commands
from discord.ext.commands.cooldowns import BucketType
from discord.http import handle_message_parameters
from json import JSONDecoder, JSONEncoder

from redis import asyncio as aioredis

from classes.badges import Badge
from classes.bucket_cooldown import Cooldown, CooldownMapping
from classes.classes import (
    Bard,
    Breathcaller,
    Beastmaster,
    Mage,
    Paladin,
    Paragon,
    Penitent,
    Raider,
    Ranger,
    Reaper,
    Ritualist,
    SantasHelper,
    Tank,
    Thief,
    Warrior,
)
from classes.classes import from_string as class_from_string
from classes.context import Context
from classes.endgame import (
    apply_item_progression_bonus,
    soulbound_level_from_xp,
)
from classes.equipment.repository import equipped_combat_bonus
from classes.equipment.stats import apply_component_bonus
from classes.enums import DonatorRank
from classes.exceptions import GlobalCooldown
from classes.http import ProxiedClientSession
from classes.items import ALL_ITEM_TYPES, Hand, ItemType
from utils import boot_cogs, i18n, paginator, random
from utils import misc as rpgtools
from utils.cache import cache
from utils.checks import user_is_patron
from utils.config import ConfigLoader
from utils.i18n import _


LEVEL_100_ANNOUNCE_CHANNEL_ID = 1406296535443963935
CITY_VAULT_MULTIPLIERS = {
    0: (1, 1),
    1: (3, 2),
    2: (2, 1),
    3: (3, 1),
    4: (4, 1),
}


class TierLookupUnavailable(Exception):
    """A donator rank lookup where Discord refused a guild. Carries the partial answer."""

    def __init__(self, result):
        super().__init__("donator rank lookup incomplete")
        self.result = result


class Bot(commands.AutoShardedBot):
    def __init__(self, **kwargs):
        self.cluster_name = kwargs.pop("cluster_name")
        self.cluster_id = kwargs.pop("cluster_id")
        self.cluster_count = kwargs.pop("cluster_count")
        self.config = ConfigLoader("config.toml")
        mentions = AllowedMentions.none()
        mentions.users = True

        # Hacky way to ensure we have message content on a beta bot
        if self.config.bot.is_beta:
            kwargs["intents"].message_content = True

        super().__init__(
            allowed_mentions=mentions,
            command_prefix=self.command_prefix,
            **kwargs,
        )  # we overwrite the prefix when it is connected

        # setup stuff
        self.version = self.config.bot.version
        self.paginator = paginator
        self.BASE_URL = self.config.external.base_url
        self.bans = set()
        self.support_server_id = self.config.game.support_server_id
        self.linecount = 0
        self.make_linecount()

        self.all_prefixes = {}
        self.activity = discord.Game(
            name=f"Fable v{self.version}"
            if self.config.bot.is_beta
            else self.BASE_URL
        )
        self.logger = logging.getLogger()

        # global cooldown
        self.add_check(self.global_cooldown, call_once=True)

        # we assume the bot is created for use right now
        self.launch_time = datetime.datetime.now()
        self.eligible_for_cooldown_reduce = set()  # caching
        self.not_eligible_for_cooldown_reduce = set()  # caching

        self.normal_cooldown = CooldownMapping(
            Cooldown(3, 3, 1, 3, commands.BucketType.user)
        )
        self.donator_cooldown = CooldownMapping(
            Cooldown(3, 3, 1, 2, commands.BucketType.user)
        )
        self._city_war_tables_ready = False
        self._city_war_table_lock = asyncio.Lock()
        self._xp_watch_tables_ready = False
        self._xp_watch_table_lock = asyncio.Lock()
        self._xp_watch_user_ids = set()



    def __repr__(self):
        return "<Bot>"

    async def is_owner(self, user: discord.User) -> bool:
        if self.config.bot.is_custom:
            return False
        return await super().is_owner(user)

    async def global_cooldown(self, ctx: commands.Context):
        """
        A function that enables a global per-user cooldown
        and raises a special exception based on CommandOnCooldown
        """
        if ctx.author.id in self.not_eligible_for_cooldown_reduce:
            bucket = self.normal_cooldown.get_bucket(ctx.message)
        elif ctx.author.id in self.eligible_for_cooldown_reduce:
            bucket = self.donator_cooldown.get_bucket(ctx.message)
        else:
            if await user_is_patron(self, ctx.author, "bronze"):
                self.eligible_for_cooldown_reduce.add(ctx.author.id)
                bucket = self.donator_cooldown.get_bucket(ctx.message)
            else:
                self.not_eligible_for_cooldown_reduce.add(ctx.author.id)
                bucket = self.normal_cooldown.get_bucket(ctx.message)
        retry_after = bucket.update_rate_limit()

        if retry_after:
            raise GlobalCooldown(bucket, retry_after, BucketType.user)
        else:
            return True

    def make_linecount(self):
        """Generates a total linecount of all python files"""
        for root, _dirs, files in os.walk(os.getcwd()):
            root_parts = root.split(os.sep)
            if len(root_parts) > 2 and root_parts[2].startswith("."):
                continue
            for file_ in files:
                if file_.endswith(".py"):
                    with open(os.sep.join([root, file_]), encoding="utf-8") as f:
                        self.linecount += len(f.readlines())

    async def close(self):
        await super().close()

        await self.session.close()
        await self.trusted_session.close()
        await self.pool.close()
        await self.second_pool.close()
        await self.redis.close()

    async def setup_hook(self):
        """Connects all databases and initializes sessions"""
        proxy_url = self.config.external.proxy_url
        if proxy_url is None:
            self.session = aiohttp.ClientSession()
        else:
            self.session = aiohttp.ClientSession()
        self.trusted_session = aiohttp.ClientSession()
        pool = aioredis.ConnectionPool.from_url(
            f"redis://{self.config.database.redis_host}:{self.config.database.redis_port}/{self.config.database.redis_database}",
            max_connections=20,
        )
        self.redis = aioredis.Redis(connection_pool=pool)
        database_creds = {
            "database": self.config.database.postgres_name,
            "user": self.config.database.postgres_user,
            "password": self.config.database.postgres_password,
            "host": self.config.database.postgres_host,
            "port": self.config.database.postgres_port,
        }
        self.pool = await asyncpg.create_pool(
            **database_creds, min_size=10, max_size=20, command_timeout=60.0
        )

        second_database_creds = {
            "database": self.config.second_database.postgres_name,
            "user": self.config.second_database.postgres_user,
            "password": self.config.second_database.postgres_password,
            "host": self.config.second_database.postgres_host,
            "port": self.config.second_database.postgres_port,
        }
        self.second_pool = await asyncpg.create_pool(
            **second_database_creds, min_size=10, max_size=20, command_timeout=60.0
        )

        await self._ensure_gold_ledger()

        # config.toml's cogs, plus the extra ones listed in utils/boot_cogs.py (EXTRA_COGS) that it doesn't name.
        extensions = boot_cogs.with_extras(self.config.bot.initial_extensions)
        # The armory stays closed until a GM runs `$gear switch on`.
        if "cogs.equipment" not in extensions:
            extensions.append("cogs.equipment")
        for extension in extensions:
            try:
                await self.load_extension(extension)
            except Exception:
                print(f"Failed to load extension {extension}.", file=sys.stderr)
                traceback.print_exc()

        self.redis_version = await self.get_redis_version()
        await self.load_bans()


    async def _ensure_gold_ledger(self) -> None:
        """Audit ledger of every profile/guild money change (see apply_money).

        Rows with a NULL reason are gold changes from call sites that have not
        been moved to apply_money yet; that is the alert, not an error.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Serialize concurrent startups (several bot processes).
                await conn.execute("SELECT pg_advisory_xact_lock(7340211);")
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS gold_ledger (
                        id bigserial PRIMARY KEY,
                        at timestamptz NOT NULL DEFAULT now(),
                        holder_kind text NOT NULL CHECK (holder_kind IN ('profile', 'guild')),
                        holder_id bigint NOT NULL,
                        balance_before bigint NOT NULL,
                        balance_after bigint NOT NULL,
                        delta bigint NOT NULL,
                        reason text NULL,
                        command text NULL,
                        db_txid bigint NOT NULL
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS gold_ledger_holder_idx
                    ON gold_ledger (holder_kind, holder_id, id);
                    """
                )
                await conn.execute(
                    """
                    CREATE OR REPLACE FUNCTION gold_ledger_profile_fn() RETURNS trigger AS $$
                    BEGIN
                        INSERT INTO gold_ledger
                            (holder_kind, holder_id, balance_before, balance_after,
                             delta, reason, command, db_txid)
                        VALUES
                            ('profile', NEW."user", OLD.money, NEW.money,
                             NEW.money - OLD.money,
                             nullif(current_setting('fable.gold_reason', true), ''),
                             nullif(current_setting('fable.gold_command', true), ''),
                             txid_current());
                        RETURN NULL;
                    END;
                    $$ LANGUAGE plpgsql;
                    """
                )
                await conn.execute(
                    """
                    CREATE OR REPLACE FUNCTION gold_ledger_guild_fn() RETURNS trigger AS $$
                    BEGIN
                        INSERT INTO gold_ledger
                            (holder_kind, holder_id, balance_before, balance_after,
                             delta, reason, command, db_txid)
                        VALUES
                            ('guild', NEW.id, OLD.money, NEW.money,
                             NEW.money - OLD.money,
                             nullif(current_setting('fable.gold_reason', true), ''),
                             nullif(current_setting('fable.gold_command', true), ''),
                             txid_current());
                        RETURN NULL;
                    END;
                    $$ LANGUAGE plpgsql;
                    """
                )
                # Only create each trigger when missing: DROP TRIGGER would take
                # a heavy lock on profile/guild on every restart.
                for trigger, table, fn in (
                    ("gold_ledger_profile_trg", "profile", "gold_ledger_profile_fn"),
                    ("gold_ledger_guild_trg", "guild", "gold_ledger_guild_fn"),
                ):
                    exists = await conn.fetchval(
                        "SELECT 1 FROM pg_trigger WHERE tgname = $1 "
                        "AND tgrelid = $2::regclass AND NOT tgisinternal;",
                        trigger,
                        table,
                    )
                    if not exists:
                        await conn.execute(
                            f"""
                            CREATE TRIGGER {trigger}
                            AFTER UPDATE OF money ON {table}
                            FOR EACH ROW
                            WHEN (OLD.money IS DISTINCT FROM NEW.money)
                            EXECUTE FUNCTION {fn}();
                            """
                        )

    async def apply_money(
        self,
        conn,
        holder_kind: str,
        holder_id: int,
        delta: int,
        reason: str,
        command: str | None = None,
        *,
        missing_ok: bool = False,
    ) -> int | None:
        """Add ``delta`` gold to a profile or guild and name the source in gold_ledger.

        Uses the caller's connection; the settings are transaction-local, so call
        this inside ``conn.transaction()`` when the change must be atomic with
        other writes. Returns the new balance."""
        delta = int(delta)
        if delta == 0:
            raise ValueError("apply_money: delta must not be zero")
        if holder_kind == "profile":
            table, key = "profile", "user"
        elif holder_kind == "guild":
            table, key = "guild", "id"
        else:
            raise ValueError(f"apply_money: unknown holder_kind {holder_kind!r}")
        # One statement: the CTE sets the labels (transaction-local), and the
        # AFTER ROW trigger runs at the end of this same statement, so it sees
        # them. Outside a caller's transaction the statement is its own
        # transaction, so no explicit BEGIN/SAVEPOINT round trips are needed.
        query = (
            "WITH cfg AS (SELECT set_config('fable.gold_reason', $3, true) AS r, "
            "set_config('fable.gold_command', $4, true) AS c) "
            f'UPDATE {table} SET "money"="money"+$1 FROM cfg '
            f'WHERE {table}."{key}"=$2 RETURNING {table}."money";'
        )
        new_balance = await conn.fetchval(
            query, delta, int(holder_id), str(reason or ""), str(command or "")
        )
        if conn.is_in_transaction():
            # Clear the labels so a later unconverted UPDATE in the caller's
            # transaction is not mislabelled (only needed inside a transaction).
            await conn.execute(
                "SELECT set_config('fable.gold_reason', '', true), "
                "set_config('fable.gold_command', '', true);"
            )
        if new_balance is None:
            if missing_ok:
                return None
            raise LookupError(f"apply_money: no {holder_kind} row for {holder_id}")
        return new_balance

    async def get_redis_version(self):
        """Parses the Redis version out of the INFO command"""
        info = await self.redis.execute_command("INFO")
        return info["redis_version"]

    # https://github.com/Rapptz/discord.py/blob/master/discord/ext/commands/bot.py#L131
    def user_can_interact(self, user_id: int) -> bool:
        return user_id not in self.bans

    async def process_commands(self, message: discord.Message) -> None:
        if message.author.id in self.bans:
            return
        if message.author.bot:
            return

        ctx = await self.get_context(message)
        await self.invoke(ctx)

    async def on_message_edit(self, before, after):
        """Handler for edited messages, re-executes commands"""
        if before.content != after.content and after.author.id not in self.bans:
            await self.on_message(after)

    async def invoke(self, ctx):
        """Handler for i18n, executes before any other commands or checks run"""
        locale = await self.get_cog("Locale").locale(ctx.message.author.id)
        i18n.current_locale.set(locale)
        await super().invoke(ctx)

    @property
    def uptime(self):
        """Returns the current uptime of the bot"""
        return datetime.datetime.now() - self.launch_time

    async def get_ranks_for(self, thing, conn=None):
        """Returns the rank in money and xp for a user"""
        v = self._coerce_user_id(thing)
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False

        xp = await conn.fetchval(
            'SELECT COUNT(*) FROM profile WHERE "xp">=(SELECT "xp" FROM profile WHERE "user"=$1);',
            v,
        )
        money = await conn.fetchval(
            'SELECT COUNT(*) FROM profile WHERE "money">=(SELECT "money" FROM profile WHERE "user"=$1);',
            v,
        )
        if local:
            await self.pool.release(conn)
        return money, xp

    async def get_raidstats(
        self,
        thing,
        atkmultiply=None,
        defmultiply=None,
        classes=None,
        race=None,
        guild=None,
        statatk=None,
        statdef=None,
        god=None,
        conn=None,
        return_breakdown=False,
    ):
        """Generates the raidstats for a user"""
        v = self._coerce_user_id(thing)
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        unspent_statpoints = None
        if (
            atkmultiply is None
            or defmultiply is None
            or classes is None
            or guild is None
            or statatk is None
            or statdef is None
        ):
            row = await conn.fetchrow('SELECT * FROM profile WHERE "user"=$1;', v)
            atkmultiply, defmultiply, classes, race, guild, user_god, statatk, statdef = (
                row["atkmultiply"],
                row["defmultiply"],
                row["class"],
                row["race"],
                row["guild"],
                row["god"],
                row["statatk"],
                row["statdef"],
            )
            unspent_statpoints = row["statpoints"]
            if god is not None and god != user_god:
                raise ValueError()
        damage, armor = await self.get_damage_armor_for(
            v, classes=classes, race=race, conn=conn, include_equipment=True
        )
        profile_attack_multiplier = atkmultiply
        profile_defense_multiplier = defmultiply
        city_raid_building_level = 0
        if buildings := await self.get_city_buildings(guild, conn=conn):
            city_raid_building_level = int(buildings["raid_building"] or 0)
            atkmultiply += city_raid_building_level * Decimal("0.1")
            defmultiply += city_raid_building_level * Decimal("0.1")
        classes = [class_from_string(c) for c in classes]

        statatk = Decimal(statatk)
        statdef = Decimal(statdef)

        # Now perform the operation with all Decimal components

        atkmultiply += statatk * rpgtools.STAT_ATTACK_DEFENSE_PER_POINT
        defmultiply += statdef * rpgtools.STAT_ATTACK_DEFENSE_PER_POINT

        #for c in classes:
            #if c and c.in_class_line(Raider):
                #grade = c.class_grade()
                #atkmultiply = atkmultiply + Decimal("0.1") * grade
                #defmultiply = defmultiply + Decimal("0.1") * grade
        dmg = damage * atkmultiply
        deff = armor * defmultiply
        pre_amulet_damage = dmg
        pre_amulet_defense = deff

        # Apply equipped amulet stats as a flat bonus
        amulet = await conn.fetchrow('SELECT attack, defense FROM amulets WHERE user_id=$1 AND equipped=true', v)
        amulet_attack = 0
        amulet_defense = 0
        if amulet:
            amulet_attack = amulet["attack"] or 0
            amulet_defense = amulet["defense"] or 0
            dmg += amulet_attack
            deff += amulet_defense


        if local:
            await self.pool.release(conn)
        if return_breakdown:
            return dmg, deff, {
                "equipment_class_race_attack": damage,
                "equipment_class_race_defense": armor,
                "profile_attack_multiplier": profile_attack_multiplier,
                "profile_defense_multiplier": profile_defense_multiplier,
                "city_raid_building_level": city_raid_building_level,
                "city_multiplier_bonus": Decimal(city_raid_building_level) * Decimal("0.1"),
                "allocated_attack_points": statatk,
                "allocated_defense_points": statdef,
                "unspent_stat_points": unspent_statpoints,
                "stat_point_effects": {
                    "attack": f"+{rpgtools.STAT_ATTACK_DEFENSE_PER_POINT} attack multiplier per point",
                    "defense": f"+{rpgtools.STAT_ATTACK_DEFENSE_PER_POINT} defense multiplier per point",
                    "health": f"+{rpgtools.STAT_HEALTH_PER_POINT} maximum HP per point",
                },
                "allocated_attack_multiplier_bonus": statatk * rpgtools.STAT_ATTACK_DEFENSE_PER_POINT,
                "allocated_defense_multiplier_bonus": statdef * rpgtools.STAT_ATTACK_DEFENSE_PER_POINT,
                "applied_attack_multiplier": atkmultiply,
                "applied_defense_multiplier": defmultiply,
                "pre_amulet_attack": pre_amulet_damage,
                "pre_amulet_defense": pre_amulet_defense,
                "amulet_attack": amulet_attack,
                "amulet_defense": amulet_defense,
                "raid_attack_before_specialization": dmg,
                "raid_defense_before_specialization": deff,
            }
        return dmg, deff

    async def get_raidstatsjug(
        self,
        thing,
        atkmultiply=None,
        defmultiply=None,
        classes=None,
        race=None,
        guild=None,
        god=None,
        conn=None,
    ):
        """Generates the raidstats for a user"""
        from cogs.tournament import Tournament
        v = self._coerce_user_id(thing)
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        if (
            atkmultiply is None
            or defmultiply is None
            or classes is None
            or guild is None
        ):
            row = await conn.fetchrow('SELECT * FROM profile WHERE "user"=$1;', v)
            atkmultiply, defmultiply, classes, race, guild, user_god = (
                row["atkmultiply"],
                row["defmultiply"],
                row["class"],
                row["race"],
                row["guild"],
                row["god"],
            )
            if god is not None and god != user_god:
                raise ValueError()
        damage, armor = await self.get_damage_armor_for(
            v, classes=classes, race=race, conn=conn, include_equipment=True
        )
        if buildings := await self.get_city_buildings(guild, conn=conn):
            atkmultiply += buildings["raid_building"] * Decimal("0.1")
            defmultiply += buildings["raid_building"] * Decimal("0.1")
        classes = [class_from_string(c) for c in classes]
        for c in classes:
            if c and c.in_class_line(Raider):
                grade = c.class_grade()
                atkmultiply = atkmultiply + Decimal("0.1") * grade
                defmultiply = defmultiply + Decimal("0.1") * grade
        tournament_instance = Tournament(self)
        dmgbuff = tournament_instance.get_dmgbuff()
        deffbuff = tournament_instance.get_deffbuff()

        atkmultiply = atkmultiply + dmgbuff
        defmultiply = defmultiply + deffbuff
        dmg = damage * atkmultiply
        deff = armor * defmultiply
        if local:
            await self.pool.release(conn)
        return dmg, deff

    async def get_equipped_items_for(self, thing, conn=None):
        """Fetches a list of equipped items of a user from the database"""
        v = self._coerce_user_id(thing)
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        items = await conn.fetch(
            "SELECT ai.* FROM profile p JOIN allitems ai ON (p.user=ai.owner) JOIN"
            " inventory i ON (ai.id=i.item) WHERE i.equipped IS TRUE AND p.user=$1;",
            v,
        )
        if local:
            await self.pool.release(conn)
        return items

    async def get_context(self, message, *, cls=None):
        """Overrides the default Context with a custom Context"""
        return await super().get_context(message, cls=Context)

    async def command_prefix(self, bot, message):
        """
        Returns the prefix for a message
        Will be the global_prefix in DMs,
        in guilds it will use a custom set one
        or the global_prefix
        """
        if not message.guild or self.config.bot.is_beta:
            return commands.when_mentioned_or(self.config.bot.global_prefix)(
                self, message
            )  # Use global prefix in DMs
        pref = self.all_prefixes.get(message.guild.id)
        if pref is None:
            pref = (
                await self.pool.fetchval(
                    'SELECT "prefix" FROM server WHERE "id"=$1;', message.guild.id
                )
                or self.config.bot.global_prefix
            )
            self.all_prefixes[message.guild.id] = pref
        return commands.when_mentioned_or(pref)(self, message)

    async def wait_for_dms(self, check, timeout=30):
        """
        Cross-process DM event handling, check is a dictionary
        """
        try:
            data = (
                await self.cogs["Sharding"].handler(
                    action="wait_for_dms",
                    args={"check": check, "timeout": timeout},
                    expected_count=1,
                    _timeout=timeout,
                )
            )[0]
        except IndexError:
            raise asyncio.TimeoutError()
        channel_id = int(data["channel_id"])
        return discord.Message(
            state=self._connection, channel=discord.Object(channel_id), data=data
        )

    @cache(maxsize=8096)
    async def get_user_global(self, user_id: int):
        """Fetches Discord user data across multiple processes"""
        if user := self.get_user(user_id):
            return user

        try:
            return await self.fetch_user(user_id)
        except discord.NotFound:
            return None

    async def reset_cooldown(self, ctx):
        """Resets someone's cooldown for a Context"""
        await self.redis.execute_command(
            "DEL", f"cd:{ctx.author.id}:{ctx.command.qualified_name}"
        )

    async def reset_guild_cooldown(self, ctx):
        """Resets a guild's cooldown for a Context"""
        await self.redis.execute_command(
            "DEL", f"guildcd:{ctx.character_data['guild']}:{ctx.command.qualified_name}"
        )

    async def reset_alliance_cooldown(self, ctx):
        """Resets an alliance cooldown for a Context"""
        alliance = await self.pool.fetchval(
            'SELECT alliance FROM guild WHERE "id"=$1;', ctx.character_data["guild"]
        )
        await self.redis.execute_command(
            "DEL", f"alliancecd:{alliance}:{ctx.command.qualified_name}"
        )

    async def set_cooldown(
        self, ctx_or_user_id: Context | int, cooldown: int, identifier: str = None
    ):
        """Sets someone's cooldown or overwrite it if the cd already exists"""
        if identifier is None:
            cmd_id = ctx_or_user_id.command.qualified_name
        else:
            cmd_id = identifier
        if isinstance(ctx_or_user_id, Context):
            user_id = ctx_or_user_id.author.id
        else:
            user_id = ctx_or_user_id

        await self.redis.execute_command(
            "SET",
            f"cd:{user_id}:{cmd_id}",
            cmd_id,
            "EX",
            cooldown,
        )

    async def activate_booster(self, user, type_):
        """Activates a boost of type_ for a user"""
        if type_ not in ["time", "luck", "money"]:
            raise ValueError("Not a valid booster type.")
        user = self._coerce_user_id(user)
        await self.redis.execute_command(
            "SET", f"booster:{user}:{type_}", 1, "EX", 86400
        )

    async def get_booster(self, user, type_):
        """Returns how longer a user has a booster running"""
        user = self._coerce_user_id(user)
        val = await self.redis.execute_command("TTL", f"booster:{user}:{type_}")
        return datetime.timedelta(seconds=val) if val != -2 else None

    async def start_adventure(self, user, number, time):
        """Sends a user on an adventure"""
        user = self._coerce_user_id(user)
        await self.redis.execute_command(
            "SET", f"adv:{user}", number, "EX", int(time.total_seconds()) + 15_552_000
        )  # +3 days

    async def get_adventure(self, user):
        """Returns a user's adventure"""
        user = self._coerce_user_id(user)
        ttl = await self.redis.execute_command("TTL", f"adv:{user}")
        if ttl == -2:
            return
        num = await self.redis.execute_command("GET", f"adv:{user}")
        ttl = ttl - 15_552_000
        done = ttl <= 0
        time = datetime.timedelta(seconds=ttl)
        return int(num.decode("ascii")), time, done

    async def delete_adventure(self, user):
        """Deletes a user's adventure"""
        user = self._coerce_user_id(user)
        await self.redis.execute_command("DEL", f"adv:{user}")

    async def has_money(self, user, money, conn=None):
        user = self._coerce_user_id(user)
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        val = (
            await conn.fetchval('SELECT money FROM profile WHERE "user"=$1;', user)
            >= money
        )
        if local:
            await self.pool.release(conn)
        return val

    async def has_crates(self, user, crates, rarity, conn=None):
        user = self._coerce_user_id(user)
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        cur_crates = await conn.fetchval(
            f'SELECT crates_{rarity} FROM profile WHERE "user"=$1;', user
        )
        if local:
            await self.pool.release(conn)
        return cur_crates is not None and cur_crates >= crates

    async def has_item(self, user, item, conn=None):
        user = self._coerce_user_id(user)
        if conn:
            return await conn.fetchrow(
                'SELECT * FROM allitems WHERE "owner"=$1 AND "id"=$2;', user, item
            )
        else:
            return await self.pool.fetchrow(
                'SELECT * FROM allitems WHERE "owner"=$1 AND "id"=$2;', user, item
            )

    import json
    from datetime import datetime

    async def start_guild_adventure(self, guild, difficulty, time, adventure_type):
        # Prepare the adventure data
        adventure_data = {
            'difficulty': difficulty,
            'end_time': (datetime.datetime.utcnow() + time).isoformat(),
            'is_completed': False,
            'adventure_type': adventure_type  # Ensure adventure_type is serializable
        }

        # Serialize the data to JSON
        adventure_json = json.dumps(adventure_data)

        # Store the data in Redis with an expiration time
        await self.redis.set(
            f"guildadv:{guild}",
            adventure_json,
            ex=int(time.total_seconds()) + 259200  # Adds 3 days as buffer
        )

    import json
    from datetime import datetime

    async def get_guild_adventure(self, guild):
        adventure_json = await self.redis.get(f"guildadv:{guild}")
        if adventure_json is None:
            return None

        # Deserialize the JSON string back into a dictionary
        adventure_data = json.loads(adventure_json)

        # Parse the end_time back into a datetime object
        end_time = datetime.datetime.fromisoformat(adventure_data['end_time'])

        # Calculate the remaining time
        remain_time = end_time - datetime.datetime.utcnow()

        # Determine if the adventure is completed
        is_completed = remain_time.total_seconds() <= 0

        return (
            adventure_data['difficulty'],
            remain_time,
            is_completed,
            adventure_data['adventure_type']
        )

    async def delete_guild_adventure(self, guild):
        await self.redis.execute_command("DEL", f"guildadv:{guild}")

    async def create_item(
        self, name, value, type_, damage, armor, owner, hand, element, equipped=False, conn=None
    ):
        owner = self._coerce_user_id(owner)
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        item = await conn.fetchrow(
            'INSERT INTO allitems ("owner", "name", "value", "type", "damage",'
            ' "armor", "hand", "element") VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING *;',
            owner,
            name,
            value,
            type_,
            damage,
            armor,
            hand,
            element,
        )
        await conn.execute(
            'INSERT INTO inventory ("item", "equipped") VALUES ($1, $2);',
            item["id"],
            equipped,
        )
        if local:
            await self.pool.release(conn)
        return item

    async def create_random_item(
        self, minstat, maxstat, minvalue, maxvalue, owner, insert=True, conn=None
    ):
        elements = [
            "Light",
            "Dark",
            "Corrupted",
            "Fire",
            "Water",
            "Electric",
            "Nature",
            "Wind"
        ]

        # Randomly select an element
        element = random.choice(elements)
        owner = self._coerce_user_id(owner)
        item = {}
        item["owner"] = owner
        type_ = random.choice(ALL_ITEM_TYPES)
        hand = type_.get_hand()
        item["hand"] = hand.value
        item["type_"] = type_.value
        item["damage"] = (
            random.randint(minstat, maxstat) if type_ != ItemType.Shield else 0
        )
        item["armor"] = (
            random.randint(minstat, maxstat) if type_ == ItemType.Shield else 0
        )
        item["element"] = element
        item["value"] = random.randint(minvalue, maxvalue)
        item["name"] = fn.weapon_name(type_.value)

        if hand == Hand.Both:
            item["damage"] = round(
                item["damage"] * 2
            )  # both hands = higher damage, else they would be worse
            # The issue with multiplying by 2
            # is that everything will be even
            # so we have to force uneven ones
            if random.randint(1, 2) == 1:
                item["damage"] -= 1
        if insert:
            return await self.create_item(**item, conn=conn)
        return item

    def _apply_level_memorial_caps(self, item):
        if item.get("hand") == Hand.Both.value:
            item["damage"] = min(int(item.get("damage", 0) or 0), 190)
        else:
            item["damage"] = min(int(item.get("damage", 0) or 0), 90)
            item["armor"] = min(int(item.get("armor", 0) or 0), 90)
        return item

    async def create_level_memorial_item(self, new_level, owner, *, conn=None):
        base_stat = min(round(new_level * 1.5), 95)
        item = await self.create_random_item(
            minstat=base_stat,
            maxstat=base_stat,
            minvalue=1000,
            maxvalue=1000,
            owner=owner,
            insert=False,
            conn=conn,
        )
        self._apply_level_memorial_caps(item)
        item["name"] = _("Level {new_level} Memorial").format(new_level=new_level)
        return item

    async def process_levelup(self, ctx, new_level, old_level, conn=None):
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        reward_text = ""
        stat_points_earned = rpgtools.stat_points_earned(old_level, new_level)
        if stat_points_earned > 0:
            update_query = (
                'UPDATE profile SET "statpoints" = "statpoints" + $1 '
                'WHERE "user" = $2 RETURNING "statpoints";'
            )
            new_statpoints = await conn.fetchval(
                update_query,
                stat_points_earned,
                ctx.author.id,
            )
            point_label = "stat point" if stat_points_earned == 1 else "stat points"
            reward_text += (
                f"You also received **{stat_points_earned} {point_label}** "
                f"(total: {new_statpoints}). "
            )

        if (reward := random.choice(["crates", "money", "item"])) == "crates":
            if new_level < 6:
                column = "crates_common"
                amount = new_level
                reward_text = f"**{amount}** {self.cogs['Crates'].emotes.common}"
            elif new_level < 10:
                column = "crates_uncommon"
                amount = round(new_level / 2)
                reward_text = f"**{amount}** {self.cogs['Crates'].emotes.uncommon}"
            elif new_level < 18:
                column = "crates_rare"
                amount = 2
                reward_text = f"**2** {self.cogs['Crates'].emotes.rare}"
            elif new_level < 27:
                column = "crates_rare"
                amount = 3
                reward_text = f"**3** {self.cogs['Crates'].emotes.rare}"
            else:
                column = "crates_magic"
                amount = 1
                reward_text = f"**1** {self.cogs['Crates'].emotes.magic}"
            await self.log_transaction(
                ctx,
                from_=0,
                to=ctx.author.id,
                subject="crates",
                data={"Rarity": column.split("_")[1], "Amount": amount},
            )
            await self.pool.execute(
                f'UPDATE profile SET {column}={column}+$1 WHERE "user"=$2;',
                amount,
                ctx.author.id,
            )
        elif reward == "item":
            item = await self.create_level_memorial_item(
                new_level,
                ctx.author,
                conn=conn,
            )
            reward_text = _("a special weapon")
            await self.create_item(**item)
            await self.log_transaction(
                ctx,
                from_=1,
                to=ctx.author.id,
                subject="Memorial Item",
                data={"Name": item["name"], "Value": 1000},
                conn=conn,
            )
        elif reward == "money":
            money = new_level * 1000
            await self.apply_money(
                conn, "profile", ctx.author.id, money, "level_up", "level_up"
            )
            await self.log_transaction(
                ctx,
                from_=1,
                to=ctx.author.id,
                subject="Level Up!",
                data={"Gold": money},
                conn=conn,
            )
            reward_text = f"**${money}**"

        additional_parts = []
        if old_level < 12 and new_level >= 12:
            additional_parts.append(
                _("You can now choose your second class using `{prefix}class`!").format(
                    prefix=ctx.clean_prefix
                )
            )
        if old_level < 100 <= new_level:
            additional_parts.append(
                _("You can now claim an Ascension Mantle using `{prefix}ascension`!").format(
                    prefix=ctx.clean_prefix
                )
            )
        if old_level < 100 <= new_level and await self._grant_eternal_sovereign_badge(
            ctx.author.id,
            conn=conn,
        ):
            additional_parts.append(_("You also unlocked the **Eternal Sovereign** badge!"))
        if old_level < 100 <= new_level:
            await self._announce_level_100(ctx.author.id)
        additional = " ".join(additional_parts)

        if local:
            await self.pool.release(conn)

        if reward == "item":
            type = item["type_"]
            if item["armor"] >= 1:
                stat = item["armor"]
                user = await self.fetch_user(ctx.author.id)
                await ctx.send(
                    _(
                        f"{user.mention} reached a new level: **{new_level}** :star:! You received {reward}! A memorial **{type}** with **{stat}** armor "
                        f"as a reward :tada:! {additional}"
                    )
                )
            else:
                stat = item["damage"]
                user = await self.fetch_user(ctx.author.id)
                await ctx.send(
                    _(
                        f"{user.mention} reached a new level: **{new_level}** :star:! You received {reward}! A memorial **{type}** with **{stat}** damage "
                        f"as a reward :tada:! {additional}"
                    )
                )


        else:
            user = await self.fetch_user(ctx.author.id)
            await ctx.send(
                _(
                    f"{user} reached a new level: **{new_level}** :star:! You received {reward} "
                    "as a reward :tada:! {additional}"
                ).format(user=user.mention, new_level=new_level, reward=reward_text, additional=additional)
            )

    async def _grant_eternal_sovereign_badge(self, user_id: int, *, conn) -> bool:
        profile_row = await conn.fetchrow(
            'SELECT "badges" FROM profile WHERE "user" = $1;',
            user_id,
        )
        if profile_row is None:
            return False

        raw_badges = profile_row["badges"]
        try:
            current_badges = Badge(0) if raw_badges is None else Badge.from_db(raw_badges)
        except Exception:
            current_badges = Badge(0)

        if current_badges & Badge.ETERNAL_SOVEREIGN:
            return False

        await conn.execute(
            'UPDATE profile SET "badges" = $1 WHERE "user" = $2;',
            (current_badges | Badge.ETERNAL_SOVEREIGN).to_db(),
            user_id,
        )
        return True

    async def _announce_level_100(self, user_id: int) -> bool:
        channel = self.get_channel(LEVEL_100_ANNOUNCE_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(LEVEL_100_ANNOUNCE_CHANNEL_ID)
            except (discord.Forbidden, discord.HTTPException, discord.NotFound):
                return False

        try:
            await channel.send(
                f"The realm bears witness: <@{user_id}> has reached Level 100."
            )
        except (discord.Forbidden, discord.HTTPException):
            return False
        return True

    async def process_guildlevelup(self, ctx, user_id, new_level, old_level, conn=None):
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        reward_text = ""
        stat_points_earned = rpgtools.stat_points_earned(old_level, new_level)
        if stat_points_earned > 0:
            update_query = (
                'UPDATE profile SET "statpoints" = "statpoints" + $1 '
                'WHERE "user" = $2 RETURNING "statpoints";'
            )
            new_statpoints = await conn.fetchval(
                update_query,
                stat_points_earned,
                user_id,
            )
            point_label = "stat point" if stat_points_earned == 1 else "stat points"
            reward_text += (
                f"You also received **{stat_points_earned} {point_label}** "
                f"(total: {new_statpoints}). "
            )

        if (reward := random.choice(["crates", "money", "item"])) == "crates":
            if new_level < 6:
                column = "crates_common"
                amount = new_level
                reward_text = f"**{amount}** {self.cogs['Crates'].emotes.common}"
            elif new_level < 10:
                column = "crates_uncommon"
                amount = round(new_level / 2)
                reward_text = f"**{amount}** {self.cogs['Crates'].emotes.uncommon}"
            elif new_level < 18:
                column = "crates_rare"
                amount = 2
                reward_text = f"**2** {self.cogs['Crates'].emotes.rare}"
            elif new_level < 27:
                column = "crates_rare"
                amount = 3
                reward_text = f"**3** {self.cogs['Crates'].emotes.rare}"
            else:
                column = "crates_magic"
                amount = 1
                reward_text = f"**1** {self.cogs['Crates'].emotes.magic}"
            await self.pool.execute(
                f'UPDATE profile SET {column}={column}+$1 WHERE "user"=$2;',
                amount,
                user_id,
            )
        elif reward == "item":
            item = await self.create_level_memorial_item(
                new_level,
                user_id,
                conn=conn,
            )
            reward_text = _("a special weapon")
            await self.create_item(**item)
        elif reward == "money":
            money = new_level * 1000
            await self.apply_money(
                conn, "profile", user_id, money, "level_up", "level_up"
            )
            reward_text = f"**${money}**"

        additional_parts = []
        if old_level < 12 and new_level >= 12:
            additional_parts.append(
                _("You can now choose your second class using `{prefix}class`!").format(
                    prefix=ctx.clean_prefix
                )
            )
        if old_level < 100 <= new_level:
            additional_parts.append(
                _("You can now claim an Ascension Mantle using `{prefix}ascension`!").format(
                    prefix=ctx.clean_prefix
                )
            )
        if old_level < 100 <= new_level and await self._grant_eternal_sovereign_badge(
            user_id,
            conn=conn,
        ):
            additional_parts.append(_("You also unlocked the **Eternal Sovereign** badge!"))
        if old_level < 100 <= new_level:
            await self._announce_level_100(user_id)
        additional = " ".join(additional_parts)

        if local:
            await self.pool.release(conn)

        if reward == "item":
            type = item["type_"]
            if item["armor"] >= 1:
                stat = item["armor"]
                await ctx.send(
                    _(
                        f"<@{user_id}> reached a new level: **{new_level}** :star:! You received {reward}! A memorial **{type}** with **{stat}** armor "
                        f"as a reward :tada:! {additional}"
                    )
                )
            else:
                stat = item["damage"]
                await ctx.send(
                    _(
                        f"<@{user_id}> reached a new level: **{new_level}** :star:! You received {reward}! A memorial **{type}** with **{stat}** damage "
                        f"as a reward :tada:! {additional}"
                    )
                )


        else:
            await ctx.send(
                _(
                    f"<@{user_id}> reached a new level: **{new_level}** :star:! You received {reward} "
                    f"as a reward :tada:! {additional}"
                )
            )

    async def clear_donator_cache(self, user):
        user = user if isinstance(user, int) else user.id
        await self.cogs["Sharding"].handler(
            "clear_donator_cache", 0, args={"user_id": user}
        )

    async def load_bans(self):
        bans = await self.pool.fetch('SELECT "user_id" FROM bans;')
        self.bans = {ban["user_id"] for ban in bans}
        self.logger.info(f"Loaded {len(self.bans)} bans")

    async def reload_bans(self):
        await self.cogs["Sharding"].handler("reload_bans", 0)

    def _get_patreon_booster_membership_config(self):
        ids_section = getattr(self.config, "ids", None)
        raid_ids = getattr(ids_section, "raid", {}) if ids_section else {}
        if not isinstance(raid_ids, dict):
            raid_ids = {}

        booster_guild_id = raid_ids.get("booster_guild_id", self.support_server_id)
        booster_role_id = raid_ids.get("booster_role_id")

        try:
            booster_guild_id = int(booster_guild_id) if booster_guild_id else None
        except (TypeError, ValueError):
            booster_guild_id = self.support_server_id

        try:
            booster_role_id = int(booster_role_id) if booster_role_id else None
        except (TypeError, ValueError):
            booster_role_id = None

        return booster_guild_id, booster_role_id

    def _resolve_donator_rank_from_role_ids(self, member_roles):
        top_donator_rank = None

        for role in self.config.external.donator_roles:
            try:
                role_id = int(role.id)
            except (TypeError, ValueError):
                continue

            if role_id not in member_roles:
                continue
            rank = getattr(DonatorRank, role.tier, None)
            if rank and (top_donator_rank is None or rank > top_donator_rank):
                top_donator_rank = rank

        if top_donator_rank:
            return top_donator_rank

        _booster_guild_id, booster_role_id = self._get_patreon_booster_membership_config()
        if booster_role_id and booster_role_id in member_roles:
            return DonatorRank.basic

        return None

    @staticmethod
    def _coerce_positive_int(value):
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    @staticmethod
    def _coerce_user_id(value):
        candidate = value
        for _ in range(4):
            if candidate is None:
                return None
            if isinstance(candidate, int):
                return candidate
            nested_user = getattr(candidate, "user", None)
            if nested_user is not None and nested_user is not candidate:
                candidate = nested_user
                continue
            nested_id = getattr(candidate, "id", None)
            if nested_id is not None and nested_id is not candidate:
                candidate = nested_id
                continue
            break
        return int(candidate)

    def _get_numeric_patreon_role_sources(self):
        sources = []
        ids_section = getattr(self.config, "ids", None)

        get_cog = getattr(self, "get_cog", None)
        patreon_core = get_cog("PatreonCore") if get_cog is not None else None
        if patreon_core is not None:
            guild_id = self._coerce_positive_int(getattr(patreon_core, "guild_id", None))
            role_mapping = {}
            tier_role_mapping = getattr(patreon_core, "tier_role_mapping", {})
            tier_level_mapping = getattr(patreon_core, "tier_level_mapping", {})
            if isinstance(tier_role_mapping, dict) and isinstance(tier_level_mapping, dict):
                for tier_id, role_id in tier_role_mapping.items():
                    parsed_role_id = self._coerce_positive_int(role_id)
                    parsed_tier = self._coerce_positive_int(tier_level_mapping.get(tier_id))
                    if parsed_role_id and parsed_tier:
                        role_mapping[parsed_role_id] = min(parsed_tier, 4)
            if guild_id and role_mapping:
                sources.append((guild_id, role_mapping))

        patreonstuff_ids = getattr(ids_section, "patreonstuff", {}) if ids_section else {}
        if isinstance(patreonstuff_ids, dict):
            guild_id = self._coerce_positive_int(patreonstuff_ids.get("guild_id"))
            raw_role_mapping = patreonstuff_ids.get("role_tier_mapping", {})
            role_mapping = {}
            if isinstance(raw_role_mapping, dict):
                for role_id, tier in raw_role_mapping.items():
                    parsed_role_id = self._coerce_positive_int(role_id)
                    parsed_tier = self._coerce_positive_int(tier)
                    if parsed_role_id and parsed_tier:
                        role_mapping[parsed_role_id] = min(parsed_tier, 4)
            if guild_id and role_mapping:
                sources.append((guild_id, role_mapping))

        legacy_role_mapping = {}
        legacy_tier_names = {
            name: int(rank.value) for name, rank in DonatorRank.__members__.items()
        }
        for role in self.config.external.donator_roles:
            parsed_role_id = self._coerce_positive_int(getattr(role, "id", None))
            parsed_tier = legacy_tier_names.get(str(getattr(role, "tier", "")).strip().lower())
            if parsed_role_id and parsed_tier:
                legacy_role_mapping[parsed_role_id] = parsed_tier
        if self.support_server_id and legacy_role_mapping:
            sources.append((self.support_server_id, legacy_role_mapping))

        def resolve_role_id(guild_id, role):
            parsed_role_id = self._coerce_positive_int(getattr(role, "id", None))
            if parsed_role_id:
                return parsed_role_id

            role_name = str(getattr(role, "name", "") or "").strip().casefold()
            if not role_name:
                return None

            guild = self.get_guild(guild_id)
            if not guild:
                return None

            for guild_role in getattr(guild, "roles", []):
                if str(getattr(guild_role, "name", "") or "").strip().casefold() == role_name:
                    return self._coerce_positive_int(getattr(guild_role, "id", None))
            return None

        kofi_sources = {}
        for role in getattr(self.config.external, "kofi_donator_roles", []):
            parsed_tier = legacy_tier_names.get(
                str(getattr(role, "tier", "")).strip().lower()
            )
            guild_id = self._coerce_positive_int(getattr(role, "guild_id", None))
            if not guild_id:
                guild_id = self.support_server_id
            parsed_role_id = resolve_role_id(guild_id, role)
            if parsed_role_id and parsed_tier and guild_id:
                kofi_sources.setdefault(guild_id, {})[parsed_role_id] = parsed_tier
        for guild_id, role_mapping in kofi_sources.items():
            if role_mapping:
                sources.append((guild_id, role_mapping))

        return sources

    def _resolve_numeric_patreon_tier_from_role_ids(self, member_roles, *, include_booster: bool = True):
        highest_tier = 0
        member_role_ids = {int(role_id) for role_id in member_roles}

        for _guild_id, role_mapping in self._get_numeric_patreon_role_sources():
            for role_id, tier in role_mapping.items():
                if role_id in member_role_ids:
                    highest_tier = max(highest_tier, int(tier))

        if include_booster:
            _booster_guild_id, booster_role_id = self._get_patreon_booster_membership_config()
            if booster_role_id and booster_role_id in member_role_ids:
                highest_tier = max(highest_tier, 1)

        return highest_tier

    SUPPORTER_STATUS_TTL = 300

    async def get_supporter_status(self, user_id) -> dict:
        """{"tier": paid tier 0-4, "booster": bool} for profile flair. Cached 5 minutes.

        Boosters count as tier 1 for perks, and that 1 gets saved on the
        profile, where it stays after they stop boosting. For flair we only
        want a paid tier, so a saved tier of 1 counts only when a paid Patreon
        role backs it. Saved tiers of 2 and up always count. A tier-1 key
        redeemer without the role shows no tier pill; perks are unaffected.
        """
        user_id = self._coerce_user_id(user_id)
        cache = self.__dict__.setdefault("_supporter_status_cache", {})
        now = time.monotonic()
        hit = cache.get(user_id)
        if hit and hit[0] > now:
            return dict(hit[1])
        status = await self._lookup_supporter_status(user_id)
        if len(cache) > 5000:
            cache.clear()
        cache[user_id] = (now + self.SUPPORTER_STATUS_TTL, status)
        return dict(status)

    async def _lookup_supporter_status(self, user_id) -> dict:
        # A Legendary Hero's alt borrows tier 4 for perks, not for flair: use its own tier.
        try:
            stored = await self.pool.fetchval(
                'SELECT COALESCE(g.previous_tier, p."tier") FROM profile p '
                'LEFT JOIN alt_tier_grants g ON g.alt = p."user" WHERE p."user" = $1;',
                user_id,
            )
        except asyncpg.UndefinedTableError:
            stored = await self.pool.fetchval('SELECT "tier" FROM profile WHERE "user" = $1;', user_id)
        try:
            stored = int(stored or 0)
        except (TypeError, ValueError):
            stored = 0
        booster_guild_id, booster_role_id = self._get_patreon_booster_membership_config()
        paid_role_tier = 0
        booster = False
        for guild_id in self._get_patreon_tier_lookup_guild_ids():
            member = await self._fetch_member_for_tier_lookup(guild_id, user_id)
            if member is None:
                continue
            roles = {int(role) for role in member.get("roles", [])}
            paid_role_tier = max(
                paid_role_tier,
                self._resolve_numeric_patreon_tier_from_role_ids(roles, include_booster=False),
            )
            if booster_role_id and int(booster_role_id) in roles and (
                booster_guild_id is None or int(guild_id) == int(booster_guild_id)
            ):
                booster = True
        paid = max(paid_role_tier, stored if stored >= 2 else 0)
        return {"tier": max(0, min(int(paid), 4)), "booster": booster}

    def _get_patreon_tier_lookup_guild_ids(self):
        guild_ids = []
        for guild_id, _role_mapping in self._get_numeric_patreon_role_sources():
            if guild_id and guild_id not in guild_ids:
                guild_ids.append(guild_id)

        booster_guild_id, _booster_role_id = self._get_patreon_booster_membership_config()
        for guild_id in (self.support_server_id, booster_guild_id):
            if guild_id and guild_id not in guild_ids:
                guild_ids.append(guild_id)

        return guild_ids

    async def _fetch_member_for_tier_lookup(self, guild_id, user_id, errors=None):
        """Raw member data from one tier guild, or None.

        Not being in the guild is normal. Discord refusing the lookup (the bot
        was removed from a configured server, missing access, an outage) must
        not break every patron and booster command, so it is skipped and
        logged once per guild.
        """
        try:
            return await self.http.get_member(guild_id, user_id)
        except discord.NotFound:
            return None
        except discord.HTTPException as exc:
            if errors is not None:
                errors.append(guild_id)
            warned = self.__dict__.setdefault("_tier_lookup_warned_guilds", set())
            if guild_id not in warned:
                warned.add(guild_id)
                logging.getLogger(__name__).warning(
                    "Donator tier lookup skipped guild %s (HTTP %s: %s). "
                    "Check that the bot is still in this server.",
                    guild_id,
                    getattr(exc, "status", "?"),
                    getattr(exc, "text", exc),
                )
            return None

    @cache(maxsize=8096)
    async def get_donator_rank(self, user_id):
        booster_guild_id, _booster_role_id = self._get_patreon_booster_membership_config()
        guild_ids = []
        for guild_id in (self.support_server_id, booster_guild_id):
            if guild_id and guild_id not in guild_ids:
                guild_ids.append(guild_id)

        if not guild_ids:
            return False

        found_member = False
        errored = []
        for guild_id in guild_ids:
            member = await self._fetch_member_for_tier_lookup(guild_id, user_id, errors=errored)
            if member is None:
                continue

            found_member = True
            member_roles = [int(i) for i in member.get("roles", [])]
            if rank := self._resolve_donator_rank_from_role_ids(member_roles):
                return rank

        result = None if found_member else False
        if errored:
            # Raising keeps this answer out of the cache; a Discord blip must not
            # stick a supporter as "not a donator" until restart.
            raise TierLookupUnavailable(result)
        return result

    async def get_donator_rank_safe(self, user_id):
        """`get_donator_rank`, but a lookup Discord refused reads as no rank instead of raising."""
        try:
            return await self.get_donator_rank(user_id)
        except TierLookupUnavailable as exc:
            return exc.result

    async def get_effective_donator_tier(self, user_id, *, sync_profile: bool = False) -> int:
        user_id = self._coerce_user_id(user_id)

        row = await self.pool.fetchrow(
            'SELECT "tier" FROM profile WHERE "user" = $1;',
            user_id,
        )
        stored_tier = row["tier"] if row else 0
        try:
            effective_tier = int(stored_tier or 0)
        except (TypeError, ValueError):
            effective_tier = 0

        role_tier = 0
        found_member = False
        for guild_id in self._get_patreon_tier_lookup_guild_ids():
            member = await self._fetch_member_for_tier_lookup(guild_id, user_id)
            if member is None:
                continue

            found_member = True
            member_roles = [int(i) for i in member.get("roles", [])]
            role_tier = max(role_tier, self._resolve_numeric_patreon_tier_from_role_ids(member_roles))

        if role_tier < 1 and not found_member:
            role_rank = await self.get_donator_rank_safe(user_id)
            if role_rank:
                role_tier = max(role_tier, min(int(role_rank.value), 4))

        effective_tier = max(effective_tier, role_tier)

        if sync_profile and row is not None:
            try:
                stored_tier_value = int(stored_tier or 0)
            except (TypeError, ValueError):
                stored_tier_value = 0

            if effective_tier > stored_tier_value:
                await self.pool.execute(
                    'UPDATE profile SET "tier" = $1 WHERE "user" = $2;',
                    effective_tier,
                    user_id,
                )

        return effective_tier

    async def get_damage_armor_for(
        self, user, items=None, classes=None, race=None, conn=None, include_equipment=False
    ):
        user = self._coerce_user_id(user)
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        if items is None:
            items = await self.get_equipped_items_for(user, conn=conn)
        if not classes or not race:
            row = await conn.fetchrow('SELECT * FROM profile WHERE "user"=$1;', user)
            classes, race = row["class"], row["race"]

        def item_field(raw_item, key, default=None):
            try:
                return raw_item[key]
            except (KeyError, IndexError, TypeError):
                return default

        item_ids = [
            int(item_field(item, "id"))
            for item in items
            if item_field(item, "id") is not None
        ]
        star_map: dict[int, int] = {}
        soulbound_item_id: int | None = None
        soulbound_level = 0
        if item_ids:
            try:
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
                        user,
                        item_ids,
                    )
                    if soulbound_row:
                        soulbound_item_id = int(soulbound_row["item_id"])
                        soulbound_level = soulbound_level_from_xp(soulbound_row["xp"])
            except Exception:
                star_map = {}
                soulbound_item_id = None
                soulbound_level = 0

        gear_pct = Decimal("0")
        gear_armor = Decimal("0")
        if include_equipment and getattr(self, "equipment_combat_enabled", False):
            try:
                gear_pct, gear_armor = await equipped_combat_bonus(conn, user)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Equipment bonus skipped for user %s", user
                )
                gear_pct = Decimal("0")
                gear_armor = Decimal("0")

        if local:
            await self.pool.release(conn)

        weapon_damage = 0
        armor = 0
        bonus_damage = 0
        bonus_armor = 0

        classes = [i for c in classes if (i := class_from_string(c))]
        is_paragon = any(c.in_class_line(Paragon) for c in classes)
        is_ranger = any(c.in_class_line(Ranger) for c in classes)
        is_warrior = any(c.in_class_line(Warrior) for c in classes)
        is_thief = any(c.in_class_line(Thief) for c in classes)
        is_raider = any(c.in_class_line(Raider) for c in classes)
        is_paladin = any(c.in_class_line(Paladin) for c in classes)
        is_reaper = any(c.in_class_line(Reaper) for c in classes)
        is_tank = any(c.in_class_line(Tank) for c in classes)
        is_bard = any(c.in_class_line(Bard) for c in classes)
        is_beastmaster = any(c.in_class_line(Beastmaster) for c in classes)
        is_santas_helper = any(c.in_class_line(SantasHelper) for c in classes)
        is_penitent = any(c.in_class_line(Penitent) for c in classes)
        is_caster = any(
            c.in_class_line(Mage) or c.in_class_line(Ritualist) or c.in_class_line(Breathcaller)
            for c in classes
        )

        for item in items:
            item_id = int(item_field(item, "id")) if item_field(item, "id") is not None else 0
            item_soulbound_level = soulbound_level if item_id == soulbound_item_id else 0
            item_damage, item_armor, _bonus_pct = apply_item_progression_bonus(
                item_field(item, "damage", 0),
                item_field(item, "armor", 0),
                stars=star_map.get(item_id, 0),
                soulbound_level=item_soulbound_level,
            )
            weapon_damage += item_damage
            armor += item_armor

            type_ = ItemType.from_string(item["type"])
            if type_ == ItemType.Spear and (is_paragon or is_beastmaster):
                bonus_damage += 5
            elif (type_ == ItemType.Dagger or type_ == ItemType.Knife) and (
                is_thief or is_bard
            ):
                bonus_damage += 5
            elif type_ == ItemType.Sword and (is_warrior or is_penitent):
                bonus_damage += 5
            elif type_ == ItemType.Bow and is_ranger:
                bonus_damage += 10
            elif type_ == ItemType.Wand and is_caster:
                bonus_damage += 5
            elif type_ == ItemType.Axe and is_raider:
                bonus_damage += 5
            elif type_ == ItemType.Hammer and is_paladin:
                bonus_damage += 5
            elif type_ == ItemType.Scythe and is_reaper:
                bonus_damage += 10
            elif type_ == ItemType.Mace and is_santas_helper:
                bonus_damage += 5
            elif type_ == ItemType.Shield and is_tank:
                bonus_armor += 7

        lines = [class_.get_class_line() for class_ in classes]
        grades = [class_.class_grade() for class_ in classes]
        for line, grade in zip(lines, grades):
            if line == Mage:
                bonus_damage += grade
            if line == Paragon:
                bonus_damage += grade
                bonus_armor += grade
        if race in ("Human", "Dragonkin"):
            bonus_damage += 2
            bonus_armor += 2
        elif race == "Dwarf":
            bonus_damage += 1
            bonus_armor += 3
        elif race == "Elf":
            bonus_damage += 3
            bonus_armor += 1
        elif race == "Orc":
            bonus_armor += 4
        elif race == "Jikill":
            bonus_damage += 4
        elif race == "Djinn":
            bonus_damage += 5
            bonus_armor += -1
        elif race == "Shadeborn":
            bonus_damage += -1
            bonus_armor += 5
        return apply_component_bonus(
            weapon_damage,
            armor,
            bonus_damage,
            bonus_armor,
            gear_pct,
            gear_armor,
        )

    async def log_transaction(
        self, ctx, from_, to, subject, data, conn=None, command_name=None
    ):
        """Logs a transaction.

        ``ctx`` may be ``None`` (button/modal interactions have no context); pass
        ``command_name`` then so the log still says where the money moved."""
        from_ = from_.id if isinstance(from_, (discord.Member, discord.User)) else from_
        to = to.id if isinstance(to, (discord.Member, discord.User)) else to
        timestamp = datetime.datetime.now()
        # No subject allowlist: a new subject string must never fail the money
        # movement that already happened (this used to assert).
        if not isinstance(subject, str) or not subject:
            logging.getLogger(__name__).warning(
                "log_transaction called with unusual subject %r", subject
            )

        id_map = {
            0: "Guild Bank",
            1: "Bot (added to player)",
            2: "Bot (removed from player)",
        }
        from_readable = from_ if from_ not in id_map else id_map[from_]
        to_readable = to if to not in id_map else id_map[to]

        # Convert data dictionary to a string representation
        data_ = "\n".join([f"{name}: {content}" for name, content in data.items()])

        description = f"""\
        From: {from_readable}
        To: {to_readable}
        Subject: {subject}
        Command: {command_name or (ctx.command.qualified_name if ctx is not None and getattr(ctx, "command", None) else "unknown")}
        Data: {data_}
        """

        if conn is None:
            conn = await self.pool.acquire()
            local = True
        else:
            local = False
        try:
            await conn.execute(
                'INSERT INTO transactions ("from", "to", "subject", "info", "data", "timestamp") VALUES ($1, $2, $3, $4, '
                '$5, $6);',
                from_,
                to,
                subject,
                description,
                data_,
                timestamp,
            )
        except Exception as e:
            if ctx is None:
                raise
            await ctx.send(e)
        if subject == "shop":
            await conn.execute(
                'INSERT INTO market_history ("item", "name", "value", "type",'
                ' "damage", "armor", "signature", "price", "offer") VALUES ($1, $2,'
                " $3, $4, $5, $6, $7, $8, $9);",
                data["id"],
                data["name"],
                data["value"],
                data["type"],
                data["damage"],
                data["armor"],
                data["signature"],
                data["price"],
                data["offer"],
            )
        if local:
            await self.pool.release(conn)

    async def _ensure_xp_watch_tables(self) -> None:
        if self._xp_watch_tables_ready:
            return
        async with self._xp_watch_table_lock:
            if self._xp_watch_tables_ready:
                return
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS xp_watchlist (
                        user_id bigint PRIMARY KEY,
                        added_by bigint NOT NULL,
                        note text,
                        added_at timestamp with time zone NOT NULL DEFAULT now(),
                        updated_at timestamp with time zone NOT NULL DEFAULT now()
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS xp_watch_events (
                        id bigserial PRIMARY KEY,
                        user_id bigint NOT NULL,
                        xp_delta integer NOT NULL,
                        old_xp bigint,
                        new_xp bigint,
                        source text NOT NULL,
                        command_name text,
                        guild_id bigint,
                        channel_id bigint,
                        details jsonb NOT NULL DEFAULT '{}'::jsonb,
                        created_at timestamp with time zone NOT NULL DEFAULT now()
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS xp_watch_events_user_created_idx
                    ON xp_watch_events (user_id, created_at DESC);
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS xp_watch_events_created_idx
                    ON xp_watch_events (created_at DESC);
                    """
                )
                rows = await conn.fetch("SELECT user_id FROM xp_watchlist;")
            self._xp_watch_user_ids = {int(row["user_id"]) for row in rows}
            self._xp_watch_tables_ready = True

    async def _refresh_xp_watch_cache(self, *, conn=None) -> None:
        await self._ensure_xp_watch_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            rows = await conn.fetch("SELECT user_id FROM xp_watchlist;")
            self._xp_watch_user_ids = {int(row["user_id"]) for row in rows}
        finally:
            if local:
                await self.pool.release(conn)

    async def set_xp_watch(
        self,
        *,
        user_id: int,
        enabled: bool,
        added_by: int,
        note: str | None = None,
    ) -> None:
        await self._ensure_xp_watch_tables()
        async with self.pool.acquire() as conn:
            if enabled:
                await conn.execute(
                    """
                    INSERT INTO xp_watchlist (user_id, added_by, note, updated_at)
                    VALUES ($1, $2, $3, now())
                    ON CONFLICT (user_id)
                    DO UPDATE SET
                        added_by = EXCLUDED.added_by,
                        note = EXCLUDED.note,
                        updated_at = now();
                    """,
                    int(user_id),
                    int(added_by),
                    note,
                )
            else:
                await conn.execute(
                    "DELETE FROM xp_watchlist WHERE user_id = $1;",
                    int(user_id),
                )
            await self._refresh_xp_watch_cache(conn=conn)

    async def fetch_xp_watchlist(self) -> list[dict]:
        await self._ensure_xp_watch_tables()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT user_id, added_by, note, added_at, updated_at
                FROM xp_watchlist
                ORDER BY added_at DESC;
                """
            )
        return [dict(row) for row in rows]

    async def fetch_xp_watch_events(self, *, user_id: int, limit: int = 50) -> list[dict]:
        await self._ensure_xp_watch_tables()
        safe_limit = max(1, min(int(limit), 200))
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, user_id, xp_delta, old_xp, new_xp, source, command_name,
                       guild_id, channel_id, details, created_at
                FROM xp_watch_events
                WHERE user_id = $1
                ORDER BY created_at DESC
                LIMIT $2;
                """,
                int(user_id),
                safe_limit,
            )
        return [dict(row) for row in rows]

    async def log_xp_watch_event(
        self,
        *,
        ctx,
        user_id: int,
        delta: int,
        source: str,
        details: dict | None = None,
        before_xp: int | None = None,
        after_xp: int | None = None,
        conn=None,
    ) -> None:
        try:
            xp_delta = int(delta)
        except (TypeError, ValueError):
            return
        if xp_delta <= 0:
            return
        if not hasattr(self, "pool"):
            return

        try:
            await self._ensure_xp_watch_tables()
        except Exception:
            return

        if int(user_id) not in self._xp_watch_user_ids:
            return

        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            if after_xp is None:
                after_xp = await conn.fetchval(
                    'SELECT "xp" FROM profile WHERE "user"=$1;',
                    int(user_id),
                )
            if after_xp is not None:
                after_xp = int(after_xp)
            if before_xp is None and after_xp is not None:
                before_xp = after_xp - xp_delta
            if before_xp is not None:
                before_xp = int(before_xp)

            command_name = None
            guild_id = None
            channel_id = None
            if ctx is not None:
                command = getattr(ctx, "command", None)
                if command is not None:
                    command_name = getattr(command, "qualified_name", str(command))
                guild = getattr(ctx, "guild", None)
                channel = getattr(ctx, "channel", None)
                guild_id = getattr(guild, "id", None)
                channel_id = getattr(channel, "id", None)

            if isinstance(details, dict):
                details_payload = details
            elif details is None:
                details_payload = {}
            else:
                details_payload = {"detail": str(details)}

            await conn.execute(
                """
                INSERT INTO xp_watch_events (
                    user_id, xp_delta, old_xp, new_xp, source, command_name,
                    guild_id, channel_id, details
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb);
                """,
                int(user_id),
                xp_delta,
                before_xp,
                after_xp,
                str(source),
                command_name,
                guild_id,
                channel_id,
                json.dumps(details_payload, default=str),
            )
        except Exception:
            return
        finally:
            if local:
                await self.pool.release(conn)

    async def public_log(self, event: str):
        with handle_message_parameters(content=event) as params:
            await self.http.send_message(
                self.config.game.bot_event_channel, params=params
            )

    async def _ensure_city_war_tables(self) -> None:
        if self._city_war_tables_ready:
            return
        async with self._city_war_table_lock:
            if self._city_war_tables_ready:
                return
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS city_guards (
                        user_id bigint PRIMARY KEY,
                        guild_id bigint NOT NULL,
                        city text NOT NULL,
                        assigned_by bigint NOT NULL,
                        assigned_at timestamp with time zone NOT NULL DEFAULT now()
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS city_guards_city_idx
                    ON city_guards (city);
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS city_guards_guild_idx
                    ON city_guards (guild_id);
                    """
                )
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS city_guard_pet (
                        city text PRIMARY KEY,
                        guild_id bigint NOT NULL,
                        user_id bigint NOT NULL,
                        pet_id bigint NOT NULL,
                        assigned_by bigint NOT NULL,
                        assigned_at timestamp with time zone NOT NULL DEFAULT now()
                    );
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS city_guard_pet_guild_idx
                    ON city_guard_pet (guild_id);
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS city_guard_pet_user_idx
                    ON city_guard_pet (user_id);
                    """
                )
                await conn.execute(
                    """
                    ALTER TABLE defenses
                    ADD COLUMN IF NOT EXISTS slot_id text;
                    """
                )
                await conn.execute(
                    """
                    ALTER TABLE guild
                    ADD COLUMN IF NOT EXISTS city_attack_channel bigint;
                    """
                )
                await conn.execute(
                    """
                    ALTER TABLE guild
                    ADD COLUMN IF NOT EXISTS city_attack_role_id bigint;
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS defenses_city_slot_idx
                    ON defenses (city, slot_id);
                    """
                )
                await conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS defenses_city_slot_unique_idx
                    ON defenses (city, slot_id)
                    WHERE slot_id IS NOT NULL;
                    """
                )
            self._city_war_tables_ready = True

    def normalize_city_vault_tier(self, tier: int | None) -> int:
        if tier is None:
            return 0
        return max(0, min(int(tier), 4))

    def get_city_vault_multiplier(self, tier: int | None) -> tuple[int, int]:
        return CITY_VAULT_MULTIPLIERS[self.normalize_city_vault_tier(tier)]

    def get_guild_bank_base_limit(self, guild) -> int:
        return int(guild["banklimit"])

    def get_city_config_map(self) -> dict:
        cities = getattr(self.config, "cities", None)
        if isinstance(cities, dict):
            return cities

        values = getattr(self.config, "values", None)
        if isinstance(values, dict):
            raw_cities = values.get("cities", {})
            if isinstance(raw_cities, dict):
                return raw_cities

        return {}

    def get_city_config(self, city_name: str | None) -> dict | None:
        if not city_name:
            return None

        cities = self.get_city_config_map()
        if not cities:
            return None

        direct_match = cities.get(str(city_name).lower())
        if direct_match:
            return direct_match

        normalized_name = str(city_name).strip().lower()
        for config_city in cities.values():
            if str(config_city.get("name", "")).strip().lower() == normalized_name:
                return config_city
        return None

    def get_city_vault_tier(self, city=None) -> int:
        if not city:
            return 0

        tier = None
        city_name = None

        if isinstance(city, dict):
            tier = city.get("tier")
            city_name = city.get("name")
        else:
            try:
                tier = city["tier"]
            except (KeyError, IndexError, TypeError):
                tier = None
            try:
                city_name = city["name"]
            except (KeyError, IndexError, TypeError):
                city_name = None

        if tier is None:
            config_city = self.get_city_config(city_name)
            if config_city:
                tier = config_city.get("tier")

        return self.normalize_city_vault_tier(tier)

    def get_guild_effective_banklimit(self, guild, city=None) -> int:
        base_limit = self.get_guild_bank_base_limit(guild)
        if not city:
            return base_limit
        numerator, denominator = self.get_city_vault_multiplier(
            self.get_city_vault_tier(city)
        )
        return (base_limit * numerator) // denominator

    async def get_guild_alliance_id(self, guild_id: int, conn=None) -> int | None:
        if not guild_id:
            return None

        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            alliance_id = await conn.fetchval(
                'SELECT "alliance" FROM guild WHERE "id"=$1;',
                int(guild_id),
            )
            return int(alliance_id) if alliance_id is not None else None
        finally:
            if local:
                await self.pool.release(conn)

    async def get_alliance_guilds(self, alliance_id: int, conn=None) -> list:
        if not alliance_id:
            return []

        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            return await conn.fetch(
                'SELECT * FROM guild WHERE "alliance"=$1 ORDER BY "id" ASC;',
                int(alliance_id),
            )
        finally:
            if local:
                await self.pool.release(conn)

    async def get_owned_city(self, guild_id: int, conn=None):
        if not guild_id:
            return False
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            alliance_id = await self.get_guild_alliance_id(guild_id, conn=conn)
            if not alliance_id:
                return False
            return await conn.fetchrow('SELECT * FROM city WHERE "owner"=$1;', alliance_id)
        finally:
            if local:
                await self.pool.release(conn)

    async def get_guild_bank_caps(self, guild_id: int, conn=None) -> dict | None:
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            guild = await conn.fetchrow('SELECT * FROM guild WHERE "id"=$1;', guild_id)
            if not guild:
                return None
            city = await self.get_owned_city(guild_id, conn=conn)
            return {
                "guild": guild,
                "city": city,
                "base_limit": self.get_guild_bank_base_limit(guild),
                "effective_limit": self.get_guild_effective_banklimit(guild, city=city),
                "city_tier": self.get_city_vault_tier(city),
            }
        finally:
            if local:
                await self.pool.release(conn)

    async def get_city_guard(self, user_id: int, conn=None):
        await self._ensure_city_war_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            guard = await conn.fetchrow(
                'SELECT * FROM city_guards WHERE "user_id"=$1;',
                int(user_id),
            )
            if not guard:
                return None
            valid_guard = await conn.fetchrow(
                """
                SELECT cg.*
                FROM city_guards cg
                JOIN city c ON c."name"=cg."city"
                JOIN profile p ON p."user"=cg."user_id"
                JOIN guild g ON g."id"=p."guild"
                WHERE cg."user_id"=$1
                  AND g."alliance"=c."owner";
                """,
                int(user_id),
            )
            if valid_guard:
                return valid_guard
            await conn.execute('DELETE FROM city_guards WHERE "user_id"=$1;', int(user_id))
            return None
        finally:
            if local:
                await self.pool.release(conn)

    async def get_city_guards(self, city: str, conn=None) -> list:
        await self._ensure_city_war_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            await conn.execute(
                """
                DELETE FROM city_guards cg
                WHERE cg."city"=$1
                  AND NOT EXISTS (
                    SELECT 1
                    FROM city c
                    JOIN profile p ON p."user"=cg."user_id"
                    JOIN guild g ON g."id"=p."guild"
                    WHERE c."name"=cg."city"
                      AND g."alliance"=c."owner"
                  );
                """,
                city,
            )
            return await conn.fetch(
                """
                SELECT cg.*
                FROM city_guards cg
                JOIN city c ON c."name"=cg."city"
                JOIN profile p ON p."user"=cg."user_id"
                JOIN guild g ON g."id"=p."guild"
                WHERE cg."city"=$1
                  AND g."alliance"=c."owner"
                ORDER BY cg."assigned_at" ASC;
                """,
                city,
            )
        finally:
            if local:
                await self.pool.release(conn)

    async def get_city_guard_pet(self, city: str, conn=None):
        await self._ensure_city_war_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            pet = await conn.fetchrow(
                """
                SELECT
                    cgp.*,
                    mp."name" AS "pet_name",
                    mp."alt_name",
                    mp."growth_stage",
                    mp."hp" AS "pet_hp",
                    mp."attack" AS "pet_attack",
                    mp."defense" AS "pet_defense",
                    mp."element" AS "pet_element",
                    mp."level" AS "pet_level",
                    mp."trust_level" AS "pet_trust_level",
                    mp."happiness" AS "pet_happiness",
                    mp."learned_skills" AS "pet_learned_skills",
                    mp."gm_all_skills_enabled" AS "pet_gm_all_skills_enabled"
                FROM city_guard_pet cgp
                JOIN city c ON c."name"=cgp."city"
                JOIN profile p ON p."user"=cgp."user_id"
                JOIN guild g ON g."id"=p."guild"
                JOIN monster_pets mp ON mp."id"=cgp."pet_id" AND mp."user_id"=cgp."user_id"
                WHERE cgp."city"=$1
                  AND g."alliance"=c."owner"
                  AND mp."daycare_boarding_id" IS NULL;
                """,
                city,
            )
            if pet:
                return pet
            await conn.execute('DELETE FROM city_guard_pet WHERE "city"=$1;', city)
            return None
        finally:
            if local:
                await self.pool.release(conn)

    async def clear_city_guard_pet(
        self,
        *,
        city: str | None = None,
        guild_id: int | None = None,
        user_id: int | None = None,
        pet_id: int | None = None,
        conn=None,
    ) -> None:
        await self._ensure_city_war_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            if city is not None:
                await conn.execute('DELETE FROM city_guard_pet WHERE "city"=$1;', city)
            elif guild_id is not None:
                await conn.execute(
                    'DELETE FROM city_guard_pet WHERE "guild_id"=$1;',
                    int(guild_id),
                )
            elif user_id is not None:
                await conn.execute(
                    'DELETE FROM city_guard_pet WHERE "user_id"=$1;',
                    int(user_id),
                )
            elif pet_id is not None:
                await conn.execute(
                    'DELETE FROM city_guard_pet WHERE "pet_id"=$1;',
                    int(pet_id),
                )
        finally:
            if local:
                await self.pool.release(conn)

    async def clear_city_guards(
        self,
        *,
        city: str | None = None,
        guild_id: int | None = None,
        user_id: int | None = None,
        conn=None,
    ) -> None:
        await self._ensure_city_war_tables()
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        try:
            if city is not None:
                await conn.execute('DELETE FROM city_guards WHERE "city"=$1;', city)
                await conn.execute('DELETE FROM city_guard_pet WHERE "city"=$1;', city)
            elif guild_id is not None:
                await conn.execute(
                    'DELETE FROM city_guards WHERE "guild_id"=$1;',
                    int(guild_id),
                )
                await conn.execute(
                    'DELETE FROM city_guard_pet WHERE "guild_id"=$1;',
                    int(guild_id),
                )
            elif user_id is not None:
                await conn.execute(
                    'DELETE FROM city_guards WHERE "user_id"=$1;',
                    int(user_id),
                )
                await conn.execute(
                    'DELETE FROM city_guard_pet WHERE "user_id"=$1;',
                    int(user_id),
                )
        finally:
            if local:
                await self.pool.release(conn)

    async def get_city_buildings(self, guild_id, conn=None):
        if not guild_id:  # also catches guild_id = 0
            return False
        obj = conn or self.pool
        res = await obj.fetchrow(
            'SELECT c.* FROM city c JOIN guild g ON c."owner"=g."id" WHERE'
            ' g."id"=(SELECT alliance FROM guild WHERE "id"=$1);',
            guild_id,
        )
        if not res:
            return False

        return res

    async def delete_profile(self, user: int, conn=None):
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        items = await conn.fetch('SELECT id FROM allitems WHERE "owner"=$1;', user)
        items = [i["id"] for i in items]
        await self.delete_items(items, conn=conn)
        await conn.execute('DELETE FROM pets WHERE "user"=$1;', user)
        await conn.execute('DELETE FROM user_settings WHERE "user"=$1;', user)
        await conn.execute('DELETE FROM loot WHERE "user"=$1;', user)
        await conn.execute('DELETE FROM profile WHERE "user"=$1;', user)
        if local:
            await self.pool.release(conn)

    async def delete_items(self, items, conn=None):
        local = False
        if conn is None:
            conn = await self.pool.acquire()
            local = True
        await conn.execute('DELETE FROM inventory WHERE "item"=ANY($1);', items)
        await conn.execute('DELETE FROM market WHERE "item"=ANY($1);', items)
        await conn.execute('DELETE FROM allitems WHERE "id"=ANY($1);', items)
        if local:
            await self.pool.release(conn)
