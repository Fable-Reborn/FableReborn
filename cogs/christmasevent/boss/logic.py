"""Krampus boss rules. No Discord imports, so it can be tested on its own."""

from dataclasses import dataclass, field

TEAM_NAMES = ("Snow Elves", "Gingerbread Guard")
MAX_HP = 60000
# Below this, Krampus is vulnerable. The final fight starts from here.
VULNERABLE_HP = 15000
# Most damage one player can add to the boss in one UTC day. Extra damage is not counted.
DAILY_CAP = 300
# Capped days in a season that earn the devoted reward.
DEVOTED_DAYS = 7
STRIKE_DAMAGE = (100, 300)
STRIKE_COOLDOWN_SECONDS = 30
# Krampus shards from golden presents add this much to a player's finale strikes, up to the cap.
SHARD_BONUS = 0.10
SHARD_BONUS_CAP = 0.50

PHASES = ("ticking", "vulnerable", "final", "defeated")


class BossError(Exception):
    pass


@dataclass
class BossState:
    hp: int = MAX_HP
    phase: str = "ticking"
    teams: dict = field(default_factory=dict)  # user_id -> team name
    team_damage: dict = field(default_factory=dict)  # team name -> total counted damage
    day_damage: dict = field(default_factory=dict)  # (user_id, day) -> counted damage
    capped_days: dict = field(default_factory=dict)  # user_id -> days that hit the cap
    final_damage: dict = field(default_factory=dict)  # team name -> damage in the finale
    player_final_damage: dict = field(default_factory=dict)  # user_id -> their damage in the finale
    last_strike: dict = field(default_factory=dict)  # user_id -> timestamp
    shards: dict = field(default_factory=dict)  # user_id -> Krampus shards found in presents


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


def ensure_team(state: BossState, user_id: int) -> str:
    """Puts a player on the smaller team if they are not on one yet. Returns their team."""
    if user_id in state.teams:
        return state.teams[user_id]
    counts = {name: sum(1 for team in state.teams.values() if team == name) for name in TEAM_NAMES}
    team = min(TEAM_NAMES, key=lambda name: counts[name])
    state.teams[user_id] = team
    state.team_damage.setdefault(team, 0)
    return team


def apply_damage(state: BossState, user_id: int, amount: int, day: int) -> int:
    """Adds player damage for a day, up to the daily cap. Returns how much was counted."""
    if state.phase == "defeated":
        raise BossError("Krampus is already defeated.")
    if user_id not in state.teams:
        raise BossError("That player is not on a team yet. Run `krampus assign` first.")
    if amount < 1:
        raise BossError("Damage must be at least 1.")
    used = state.day_damage.get((user_id, day), 0)
    counted = min(amount, max(0, DAILY_CAP - used))
    if counted == 0:
        raise BossError("That player has already hit the daily cap today.")
    state.day_damage[(user_id, day)] = used + counted
    if used + counted >= DAILY_CAP:
        state.capped_days[user_id] = state.capped_days.get(user_id, 0) + 1
    team = state.teams[user_id]
    state.team_damage[team] = state.team_damage.get(team, 0) + counted
    # Season damage wears him down to the vulnerable line and no further, so the finale
    # always starts with health left. Damage past the line still counts for the team.
    state.hp = max(VULNERABLE_HP, state.hp - counted)
    _update_phase(state)
    return counted


def add_shard(state: BossState, user_id: int) -> int:
    state.shards[user_id] = state.shards.get(user_id, 0) + 1
    return state.shards[user_id]


def shard_bonus(state: BossState, user_id: int) -> float:
    return min(SHARD_BONUS * state.shards.get(user_id, 0), SHARD_BONUS_CAP)


def _update_phase(state: BossState) -> None:
    if state.phase == "ticking" and state.hp <= VULNERABLE_HP:
        state.phase = "vulnerable"


def start_finale(state: BossState) -> None:
    if state.phase not in ("vulnerable", "final"):
        raise BossError("Krampus is not vulnerable yet, so the finale cannot start.")
    state.phase = "final"


def strike(state: BossState, user_id: int, now: float, rng) -> int:
    if state.phase == "defeated":
        raise BossError("Krampus is already defeated.")
    if state.phase != "final":
        raise BossError("The finale has not started.")
    if user_id not in state.teams:
        raise BossError("Only players on a team can strike.")
    previous = state.last_strike.get(user_id)
    if previous is not None and now - previous < STRIKE_COOLDOWN_SECONDS:
        wait = int(STRIKE_COOLDOWN_SECONDS - (now - previous)) + 1
        raise BossError(f"Your arm needs a moment. Strike again in {wait}s.")
    rolled = round(rng.randint(*STRIKE_DAMAGE) * (1 + shard_bonus(state, user_id)))
    damage = min(state.hp, rolled)
    state.last_strike[user_id] = now
    team = state.teams[user_id]
    state.final_damage[team] = state.final_damage.get(team, 0) + damage
    state.player_final_damage[user_id] = state.player_final_damage.get(user_id, 0) + damage
    state.hp -= damage
    if state.hp <= 0:
        state.hp = 0
        state.phase = "defeated"
    return damage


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
    """Who gets what. Team loot goes to the winning team first. Devoted players get a bonus crate."""
    winner = winning_team(state)
    team_members = [user for user, team in state.teams.items() if team == winner] if winner else []
    devoted = [user for user, days in state.capped_days.items() if days >= DEVOTED_DAYS]
    return {
        "winner": winner,
        "pet": team_members,
        "devoted": devoted,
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
