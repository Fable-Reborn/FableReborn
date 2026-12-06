"""Christmas shop rules: the catalogue, prices and purchase checks. No Discord or database imports.

Snowflakes are the currency (profile.snowflakes). Crates and the reset potion add to their profile
column. Themes are one-time event profile themes (cogs/profile/themes.py, EVENT_THEMES).
The Christmas class is not sold: there are no puzzle pieces in this shop.
"""

from dataclasses import dataclass, field

MAX_QUANTITY = 25  # per purchase, for stackable items
TEST_WALLET = 20000  # test mode: each tester gets this many pretend snowflakes


class ShopError(Exception):
    pass


@dataclass(frozen=True)
class Item:
    number: int
    name: str
    price: int
    kind: str  # "column" (adds to a profile column), "theme", or a coal trade: "shard" / "snowflakes"
    target: str  # the profile column, or the theme key
    icon: str  # file under assets/christmas, or a theme banner key
    blurb: str = ""
    currency: str = "snowflakes"  # or "coal", from advent presents
    amount: int = 1  # what one purchase gives (snowflakes for the snowflake trade)

    @property
    def stackable(self) -> bool:
        return self.kind != "theme"


CATALOGUE: tuple[Item, ...] = (
    Item(1, "Uncommon Crate", 700, "column", "crates_uncommon", "rewards/crate_uncommon.png"),
    Item(2, "Rare Crate", 1300, "column", "crates_rare", "rewards/crate_rare.png"),
    Item(3, "Magic Crate", 2000, "column", "crates_magic", "rewards/crate_magic.png"),
    Item(4, "Legendary Crate", 5700, "column", "crates_legendary", "rewards/crate_legendary.png"),
    Item(5, "Divine Crate", 8000, "column", "crates_divine", "rewards/crate_divine.png"),
    Item(6, "Mystery Crate", 1500, "column", "crates_mystery", "mystery"),
    Item(7, "Reset Potion Token", 2000, "column", "resetpotion", "resetpotion"),
    Item(8, "Hearthglow", 2500, "theme", "hearthglow", "hearthglow", "Presents on a mantel by a crackling fire."),
    Item(9, "Northstar Reindeer", 2500, "theme", "northstar", "northstar", "A reindeer with starlit antlers."),
    Item(10, "Krampusnacht", 4000, "theme", "krampusnacht", "krampusnacht", "Krampus in a red winter wood."),
    # Coal exchange: coal comes with some advent presents.
    Item(11, "Krampus Shard", 5, "shard", "shard", "krampus/krampus_normal.png", "+20% to finale strikes", "coal"),
    Item(12, "Snowflake Bundle", 3, "snowflakes", "snowflakes", "rewards/snowflake.png", "150 snowflakes", "coal", 150),
)
# Most shards worth holding: past this they add nothing (see boss.logic.SHARD_BONUS_CAP).
SHARD_LIMIT = 3
BY_NUMBER = {item.number: item for item in CATALOGUE}
THEME_ITEMS = tuple(item for item in CATALOGUE if item.kind == "theme")


def find(number: int) -> Item:
    item = BY_NUMBER.get(number)
    if item is None:
        raise ShopError(f"There is no item {number}. Pick a number from 1 to {len(CATALOGUE)}.")
    return item


def theme_item(choice: str):
    """A theme from the shop by number, key or name ("10", "krampusnacht", "Northstar Reindeer"), or None."""
    text = str(choice).strip().lower()
    for item in THEME_ITEMS:
        if text in (str(item.number), item.target, item.name.lower()):
            return item
    return None


def quote(item: Item, quantity: int, balance: int, owned_themes: set, shards: int = 0) -> int:
    """Checks a purchase and returns its total cost. Raises ShopError with a message for the player.
    `balance` is in the item's currency: snowflakes, or coal for the coal exchange."""
    if quantity < 1:
        raise ShopError("Buy at least one.")
    if not item.stackable and quantity != 1:
        raise ShopError(f"{item.name} is a profile theme. You can only own one.")
    if quantity > MAX_QUANTITY:
        raise ShopError(f"You can buy up to {MAX_QUANTITY} at a time.")
    if item.kind == "theme" and item.target in owned_themes:
        raise ShopError(f"You already own {item.name}. Equip it with `$prpg theme {item.target}`.")
    if item.kind == "shard" and shards + quantity > SHARD_LIMIT:
        room = max(0, SHARD_LIMIT - shards)
        if room == 0:
            raise ShopError(f"You already hold {shards} Krampus shards, the most that help (+60%).")
        raise ShopError(f"You hold {shards} shards. Only {room} more will help, so buy {room} at most.")
    total = item.price * quantity
    if balance < total:
        raise ShopError(f"{item.name} x{quantity} costs {total:,} {item.currency}. You have {balance:,}.")
    return total


@dataclass
class TestWallet:
    """Pretend balances and purchases for test mode. Nothing touches the database."""

    balances: dict = field(default_factory=dict)
    themes: dict = field(default_factory=dict)  # user_id -> set of theme keys
    log: list = field(default_factory=list)  # (user_id, item name, quantity, cost)

    def balance(self, user_id: int) -> int:
        return self.balances.setdefault(user_id, TEST_WALLET)

    def owned(self, user_id: int) -> set:
        return self.themes.setdefault(user_id, set())

    def buy(self, user_id: int, item: Item, quantity: int) -> int:
        cost = quote(item, quantity, self.balance(user_id), self.owned(user_id))
        self.balances[user_id] -= cost
        if item.kind == "theme":
            self.owned(user_id).add(item.target)
        self.log.append((user_id, item.name, quantity, cost))
        return cost

    def reset(self, user_id: int) -> None:
        self.balances.pop(user_id, None)
        self.themes.pop(user_id, None)
