"""Krampus boss rules. No Discord imports, so it can be tested on its own.

Krampus scales to the players who keep showing up. A "regular" is a player who has hit him on
REGULAR_DAYS different days. Each regular adds to the health the season has to wear down
(SEASON_HP_PER_REGULAR) and to the finale's health (FINALE_HP_PER_REGULAR). A player counts a
third of a regular per day played until they are a full one, so a one-day visitor adds only a
third, and he grows smoothly from day one instead of jumping later.

His health bar is the finale health (the part under the weak point) plus the season health on top.
"""

from dataclasses import dataclass, field

from ..common import KRAMPUS_EGG

TEAM_NAMES = ("Snow Elves", "Gingerbread Guard")
# Days with at least one hit before a player counts toward Krampus's health.
REGULAR_DAYS = 3
SEASON_HP_PER_REGULAR = 2000
MIN_SEASON_HP = 15000
FINALE_HP_PER_REGULAR = 1800  # the bar's weak point during the season
MIN_FINALE_HP = 8000
# Everyone on a team fights the finale automatically, so its health is set from the fighters when
# it starts. Simulated with real shard counts, he falls in round 15 or 16 of 20.
FINALE_HP_PER_FIGHTER = 3300
MIN_FINALE_FIGHT_HP = 3300
# The outnumbered rally: a smaller team's strikes are scaled up by (largest team / its size), so
# team size doesn't decide the finale. His health counts every team as if it were the largest one.
# Most damage one player can add to the boss in one UTC day. Extra damage is not counted.
DAILY_CAP = 300
# Days with at least one hit that earn the devoted reward (the season runs 21 days).
DEVOTED_DAYS = 15
# The finale plays itself, like a raid: everyone on a team is in it, players not on a team yet can
# join during the gathering, then every fighter
# strikes once a round. Each round Krampus chains a few fighters, who sit out the next round.
GATHER_MINUTES = 15
FINALE_ROUNDS = 20
ROUND_SECONDS = 20
STRIKE_DAMAGE = (100, 300)
CRIT_ROLL = 280  # a strike rolling this or more (before bonuses) is a Candy Cane Crit; it just gets a name
# Round events: each round has EVENT_CHANCE of one. They treat both teams the same, so they add
# surprise without tilting the odds. Bell Toll and Blizzard cancel out on average.
EVENT_CHANCE = 1 / 6
ROUND_EVENTS = ("bell", "blizzard", "sack", "naughty", "miracle")
EVENT_DAMAGE = {"bell": 1.25, "blizzard": 0.75}
HP_MARKS = (75, 50, 25, 10)  # Krampus says something the round his finale health drops past each
LASH_SHARE = 0.10  # share of fighters chained each round (at least one)
# Krampus shards from golden presents add this much to a player's finale strikes, up to the cap.
SHARD_BONUS = 0.20
SHARD_BONUS_CAP = 0.60
# Snowflakes paid when the finale ends.
FINALE_SNOWFLAKES = 500  # every player who struck
WINNER_SNOWFLAKES = 1000  # every member of the winning team
SLAYER_SNOWFLAKES = 500  # every player who struck, if Krampus fell before time ran out

PHASES = ("ticking", "vulnerable", "gathering", "final", "defeated", "escaped")
ENDED = ("defeated", "escaped")

# Kept for older imports: the starting bar before anyone has played.
MAX_HP = MIN_FINALE_HP + MIN_SEASON_HP
VULNERABLE_HP = MIN_FINALE_HP


class BossError(Exception):
    pass


@dataclass
class BossState:
    hp: int = MAX_HP
    max_hp: int = MAX_HP
    weak_hp: int = VULNERABLE_HP  # health left when the season is done; the finale fights this
    phase: str = "ticking"
    teams: dict = field(default_factory=dict)  # user_id -> team name
    team_damage: dict = field(default_factory=dict)  # team name -> total counted damage
    day_damage: dict = field(default_factory=dict)  # (user_id, day) -> counted damage
    capped_days: dict = field(default_factory=dict)  # user_id -> days that hit the cap
    final_damage: dict = field(default_factory=dict)  # team name -> damage in the finale
    player_final_damage: dict = field(default_factory=dict)  # user_id -> their damage in the finale
    shards: dict = field(default_factory=dict)  # user_id -> Krampus shards found in presents
    gather_ends: float = 0.0  # when the join window closes and the fight starts
    joined: list = field(default_factory=list)  # user ids who joined the finale, in join order
    chained: list = field(default_factory=list)  # fighters sitting out the next round
    rally: dict = field(default_factory=dict)  # team name -> strike multiplier, set when the fight starts
    round: int = 0  # finale rounds played
    weakened_announced: bool = False  # the "he is weakened" post went out
    rewards_granted: bool = False  # set once the finale has paid out, so it can never pay twice
    days_active: dict = field(default_factory=dict)  # user_id -> days with at least one hit
    regular_count: int = 0  # players with REGULAR_DAYS or more active days
    # Sum over players of min(active days, REGULAR_DAYS). Divided by REGULAR_DAYS it is how many
    # regulars Krampus is scaled to: a new player counts a third, then two thirds, then fully.
    regular_units: int = 0


def snake_draft(members: list, team_names=TEAM_NAMES) -> dict:
    """Deal members to teams in a snake order. Pass members sorted by activity, most active first."""
    teams = {}
    count = len(team_names)
    for position, user_id in enumerate(members):
        round_number, slot = divmod(position, count)
        team_index = slot if round_number % 2 == 0 else count - 1 - slot
        teams[user_id] = team_names[team_index]
    return teams


def assign(state: BossState, members: list) -> dict:
    """Drafts the listed players. Players who joined by playing and are not listed keep their team."""
    drafted = snake_draft(members)
    state.teams.update(drafted)
    for name in TEAM_NAMES:
        state.team_damage.setdefault(name, 0)
    return drafted


def team_strength(state: BossState) -> dict:
    """team -> (activity, head count). Activity weighs players the same way Krampus's health does:
    a third per day played, up to a full regular, so drop-ins do not count like regulars."""
    strength = {name: [0, 0] for name in TEAM_NAMES}
    for user_id, team in state.teams.items():
        strength[team][0] += min(state.days_active.get(user_id, 0), REGULAR_DAYS)
        strength[team][1] += 1
    return {name: tuple(values) for name, values in strength.items()}


def ensure_team(state: BossState, user_id: int, linked_team: str | None = None) -> str:
    """Puts a player on a team if they are not on one yet. Returns their team.

    `linked_team` is the team of their linked main or alt: they always join it, so a main and their
    alt play on the same side. Otherwise they join the weaker team: less activity (see
    team_strength), and a tie goes to the team with fewer players.
    """
    if user_id in state.teams:
        return state.teams[user_id]
    if linked_team in TEAM_NAMES:
        team = linked_team
    else:
        strength = team_strength(state)
        team = min(TEAM_NAMES, key=lambda name: strength[name])
    state.teams[user_id] = team
    state.team_damage.setdefault(team, 0)
    return team


def active_days(state: BossState) -> dict:
    """user_id -> number of days they hit Krampus."""
    return state.days_active


def regulars(state: BossState) -> int:
    return state.regular_count


def season_pool(state: BossState) -> int:
    return max(MIN_SEASON_HP, SEASON_HP_PER_REGULAR * state.regular_units // REGULAR_DAYS)


def finale_pool(state: BossState) -> int:
    return max(MIN_FINALE_HP, FINALE_HP_PER_REGULAR * state.regular_units // REGULAR_DAYS)


def refresh(state: BossState) -> None:
    """Rescales health to the current regulars. Only during the season; the finale locks it."""
    if state.phase not in ("ticking", "vulnerable"):
        return
    weak = finale_pool(state)
    pool = season_pool(state)
    dealt = sum(state.team_damage.values())  # two teams, so this is cheap
    state.weak_hp = weak
    state.max_hp = weak + pool
    if state.phase == "ticking" and dealt >= pool:
        state.phase = "vulnerable"
    # Once weakened he stays weakened, even if new regulars would have grown the season health.
    state.hp = weak if state.phase == "vulnerable" else weak + pool - dealt


def apply_damage(state: BossState, user_id: int, amount: int, day: int) -> int:
    """Adds player damage for a day, up to the daily cap. Returns how much was counted."""
    if state.phase in ENDED:
        raise BossError("Krampus is already gone.")
    if user_id not in state.teams:
        raise BossError("That player is not on a team yet. Run `krampus assign` first.")
    if amount < 1:
        raise BossError("Damage must be at least 1.")
    used = state.day_damage.get((user_id, day), 0)
    counted = min(amount, max(0, DAILY_CAP - used))
    if counted == 0:
        raise BossError("That player has already hit the daily cap today.")
    state.day_damage[(user_id, day)] = used + counted
    if used == 0:
        state.days_active[user_id] = state.days_active.get(user_id, 0) + 1
        if state.days_active[user_id] <= REGULAR_DAYS:
            state.regular_units += 1
        if state.days_active[user_id] == REGULAR_DAYS:
            state.regular_count += 1
    if used + counted >= DAILY_CAP:
        state.capped_days[user_id] = state.capped_days.get(user_id, 0) + 1
    team = state.teams[user_id]
    state.team_damage[team] = state.team_damage.get(team, 0) + counted
    # Season damage wears him down to the weak point and no further, so the finale always starts
    # with health left. Damage past that point still counts for the team.
    refresh(state)
    return counted


def weaken(state: BossState) -> None:
    """Test helper: skip the season and leave him at the weak point."""
    refresh(state)
    state.phase = "vulnerable"
    refresh(state)


def add_shard(state: BossState, user_id: int) -> int:
    state.shards[user_id] = state.shards.get(user_id, 0) + 1
    return state.shards[user_id]


def shard_bonus(state: BossState, user_id: int) -> float:
    return min(SHARD_BONUS * state.shards.get(user_id, 0), SHARD_BONUS_CAP)


def team_sizes(state: BossState) -> dict:
    """team name -> how many fighters it has in the finale."""
    sizes = {name: 0 for name in TEAM_NAMES}
    for user_id in state.joined:
        sizes[state.teams[user_id]] += 1
    return sizes


def rally_multipliers(state: BossState) -> dict:
    """team name -> strike multiplier: largest team size / this team's size. 1.0 for the largest."""
    sizes = team_sizes(state)
    largest = max(sizes.values())
    return {name: (largest / size if size else 1.0) for name, size in sizes.items()}


def finale_health(state: BossState) -> int:
    """Finale health for the fighters so far, counting every team with fighters as the largest one,
    since the rally makes a smaller team strike as hard as the largest."""
    sizes = team_sizes(state)
    fighting = [size for size in sizes.values() if size]
    effective = max(fighting) * len(fighting) if fighting else 0
    return max(MIN_FINALE_FIGHT_HP, FINALE_HP_PER_FIGHTER * effective)


def start_gathering(state: BossState, now: float) -> None:
    """Opens the finale's join window. Krampus must be vulnerable."""
    if state.phase != "vulnerable":
        raise BossError("Krampus is not vulnerable yet, so the finale cannot start.")
    refresh(state)
    state.phase = "gathering"
    # Everyone already on a team fights; Krampus's health is set from how many fighters there are.
    state.joined = sorted(state.teams)
    state.weak_hp = finale_health(state)
    state.max_hp = state.weak_hp + season_pool(state)
    state.hp = state.weak_hp
    state.gather_ends = now + GATHER_MINUTES * 60
    state.round = 0


def join_finale(state: BossState, user_id: int) -> bool:
    """Adds a fighter during the gathering (players on a team are in already). Returns False if they had already joined."""
    if state.phase != "gathering":
        raise BossError("The finale is not taking fighters right now." if state.phase != "final"
                        else "The fight has already started. Join quicker next time!")
    if user_id not in state.teams:
        raise BossError("Only players on a team can fight.")
    if user_id in state.joined:
        return False
    state.joined.append(user_id)
    # A late fighter makes him tougher by the same amount as one who was already on a team.
    grown = finale_health(state) - state.weak_hp
    if grown > 0:
        state.weak_hp += grown
        state.max_hp += grown
        state.hp += grown
    return True


def begin_fight(state: BossState) -> None:
    """Closes the join window. With nobody to fight him, Krampus escapes at once."""
    if state.phase != "gathering":
        raise BossError("There is no gathering to close.")
    state.phase = "final" if state.joined else "escaped"
    state.round = 0
    state.chained = []
    state.rally = rally_multipliers(state)  # fixed for the whole fight


def play_round(state: BossState, rng) -> dict:
    """One round: every fighter not in chains strikes, then Krampus chains a few for the next round.

    Returns what happened: round number, damage dealt, the top hit, who was chained, and who landed
    the final blow (or None).
    """
    if state.phase != "final":
        raise BossError("The fight is not running.")
    state.round += 1
    event = rng.choice(ROUND_EVENTS) if rng.random() < EVENT_CHANCE else None
    freed = list(state.chained) if event == "miracle" else []
    resting = set() if event == "miracle" else set(state.chained)
    fighters = [user for user in state.joined if user not in resting]
    rng.shuffle(fighters)
    hp_before = state.hp
    leader_before = _leader(state)
    total, top, finisher, crits, top_crit = 0, (None, 0), None, 0, False
    boost = EVENT_DAMAGE.get(event, 1.0)
    for user_id in fighters:
        team = state.teams[user_id]
        roll = rng.randint(*STRIKE_DAMAGE)
        crits += roll >= CRIT_ROLL
        rolled = round(roll * (1 + shard_bonus(state, user_id)) * state.rally.get(team, 1.0) * boost)
        damage = min(state.hp, rolled)
        if damage <= 0:
            break
        state.final_damage[team] = state.final_damage.get(team, 0) + damage
        state.player_final_damage[user_id] = state.player_final_damage.get(user_id, 0) + damage
        state.hp -= damage
        total += damage
        if damage > top[1]:
            top, top_crit = (user_id, damage), roll >= CRIT_ROLL
        if state.hp <= 0:
            state.hp = 0
            state.phase = "defeated"
            finisher = user_id
            break
    chained, naughty = [], []
    if state.phase == "final":
        share = LASH_SHARE * (2 if event == "sack" else 1)
        count = min(len(state.joined), max(1, round(len(state.joined) * share)))
        chained = rng.sample(state.joined, count)
        if event == "naughty":
            # The top hitter of EACH team goes on the list, so it never favours a side.
            for name in TEAM_NAMES:
                members = [u for u in state.joined if state.teams[u] == name and state.player_final_damage.get(u)]
                if members:
                    worst = max(members, key=lambda u: (state.player_final_damage[u], -u))
                    naughty.append(worst)
                    if worst not in chained:
                        chained.append(worst)
        if state.round >= FINALE_ROUNDS:
            state.phase = "escaped"
            chained, naughty = [], []
    state.chained = chained
    full = max(1, state.weak_hp)
    crossed = [mark for mark in HP_MARKS if hp_before > full * mark / 100 >= state.hp]
    leader = _leader(state)
    return {"round": state.round, "damage": total, "top": top, "chained": chained, "finisher": finisher,
            "fighters": len(fighters), "event": event, "freed": freed, "naughty": naughty, "crits": crits, "top_crit": top_crit,
            "crossed": crossed, "leader": leader, "lead_changed": leader_before is not None and leader != leader_before,
            "hp_share": state.hp / full}


def _leader(state: BossState) -> str | None:
    """The team ahead on finale damage, or None while level."""
    first, second = (state.final_damage.get(name, 0) for name in TEAM_NAMES)
    if first == second:
        return None
    return TEAM_NAMES[0] if first > second else TEAM_NAMES[1]


def winning_team(state: BossState) -> str | None:
    """Team with the most finale damage. A tie goes to the team with more damage over the season."""
    if not state.final_damage:
        return None
    ranked = sorted(
        TEAM_NAMES,
        key=lambda name: (state.final_damage.get(name, 0), state.team_damage.get(name, 0)),
        reverse=True,
    )
    top, second = ranked[0], ranked[1]
    if state.final_damage.get(top, 0) == state.final_damage.get(second, 0) and state.team_damage.get(top, 0) == state.team_damage.get(second, 0):
        return None
    return top


def rewards_for(state: BossState) -> dict:
    """Who gets what. Team loot goes to the winning team. Devoted players pick a bonus crate.

    `snowflakes` is user_id -> total snowflakes from the finale.
    """
    winner = winning_team(state)
    team_members = [user for user, team in state.teams.items() if team == winner] if winner else []
    devoted = [user for user, days in active_days(state).items() if days >= DEVOTED_DAYS]
    strikers = [user for user, damage in state.player_final_damage.items() if damage > 0]
    snowflakes = {}
    for user in strikers:
        snowflakes[user] = FINALE_SNOWFLAKES + (SLAYER_SNOWFLAKES if state.phase == "defeated" else 0)
    # Winning-team snowflakes go to regulars, not one-off visitors (everyone on a team strikes now).
    days = active_days(state)
    for user in team_members:
        if days.get(user, 0) >= REGULAR_DAYS:
            snowflakes[user] = snowflakes.get(user, 0) + WINNER_SNOWFLAKES
    return {
        "winner": winner,
        "pet": team_members,
        "devoted": devoted,
        "strikers": strikers,
        "snowflakes": snowflakes,
    }


def season_damage(state: BossState) -> dict:
    """user_id -> damage counted over the season (after daily caps)."""
    totals = {}
    for (user_id, _day), amount in state.day_damage.items():
        totals[user_id] = totals.get(user_id, 0) + amount
    return totals


def ranking(scores: dict) -> list:
    """[(user_id, score), ...] highest first. Ties keep a stable order by user id."""
    return sorted(((user, score) for user, score in scores.items() if score > 0), key=lambda pair: (-pair[1], pair[0]))


# Real rewards when the finale ends: the winning team gets a Krampus egg (the pet is in monsters.json).
WINNER_REWARD = (KRAMPUS_EGG, 1)
# Devoted players choose one of these with `$krampus claim` once the finale is over.
DEVOTED_CHOICES = ("crate:legendary", "crate:fortune", "crate:divine")


# ---- saving -------------------------------------------------------------------------
# JSON keys must be strings, so user ids become strings and (user, day) becomes "user:day".

_ID_MAPS = ("teams", "capped_days", "player_final_damage", "shards", "days_active")
_PLAIN = ("hp", "max_hp", "weak_hp", "phase", "gather_ends", "round", "regular_count", "regular_units",
          "rewards_granted", "weakened_announced", "team_damage", "final_damage", "joined", "chained", "rally")


def to_dict(state: BossState) -> dict:
    data = {name: getattr(state, name) for name in _PLAIN}
    for name in _ID_MAPS:
        data[name] = {str(user): value for user, value in getattr(state, name).items()}
    data["day_damage"] = {f"{user}:{day}": amount for (user, day), amount in state.day_damage.items()}
    return data


def from_dict(data: dict) -> BossState:
    state = BossState()
    for name in _PLAIN:
        if name in data:
            setattr(state, name, data[name])
    state.joined = [int(user) for user in state.joined]
    state.chained = [int(user) for user in state.chained]
    for name in _ID_MAPS:
        setattr(state, name, {int(user): value for user, value in data.get(name, {}).items()})
    state.day_damage = {
        (int(key.split(":")[0]), int(key.split(":")[1])): amount for key, amount in data.get("day_damage", {}).items()
    }
    return state
