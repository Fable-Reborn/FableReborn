# Christmas event

One loadable cog with three parts that share a holiday shelf:

- **Present shelf** (`presents/`): 25 presents on the shelf, one open per player per hour, with rare golden reveals.
- **Advent calendar** (`calendar/`): the same 25 days for everyone, unlocking at 00:00 UTC. Day 25 and some other days are a pick between two gifts.

## Advent calendar rules

- `LAUNCH_DAY` in `calendar/logic.py` is the December day the calendar goes live. Days before it are shown as missed and nobody can open them.
- Catch-up covers only the days from launch to today. The button opens the earliest waiting day first.
- A player who opens every day from launch to day 25 gets the **Advent Keeper bonus** once (`COMPLETION_BONUS`: 1 Legendary crate and 500 snowflakes).
- On the shelf, today's present has a gold glow with twinkles, and catch-up days have a blue glow. Locked days are dimmed and slightly smaller. Pick-a-gift days carry a gold rosette. Day 25 is a larger golden present. Each present has a paper tag with its day.
- The button says what it does: "Open Day 6 (2 more waiting)", or "Next gift in 5h 12m" while greyed out.
- **Krampus** (`boss/`): a boss that wears down over the season, then fights the two teams in a finale.
- **Christmas shop** (`shop/`): `$cs` sells crates, a reset potion token and three Christmas profile themes for snowflakes. It replaces the old Wintersday shop and does not sell the Christmas class (no puzzle pieces).

## Christmas shop

| # | Item | Snowflakes |
|---|---|---|
| 1-5 | Uncommon, Rare, Magic, Legendary, Divine crate | 700, 1,300, 2,000, 5,700, 8,000 |
| 6 | Mystery crate | 1,500 |
| 7 | Reset potion token | 2,000 |
| 8 | Hearthglow theme (`hearthglow`) | 2,500 |
| 9 | Northstar Reindeer theme (`northstar`) | 2,500 |
| 10 | Krampusnacht theme (`krampusnacht`) | 4,000 |

- Prices and items are in `shop/logic.py`. Crates and potions can be bought up to 25 at a time; each theme once.
- Themes are event themes in `cogs/profile/themes.py` (`EVENT_THEMES`), shown in `$prpg themes` once bought. Their banners are `assets/profile_themes/<key>.png` (1660×554; the title is drawn over the left side). Krampusnacht and Hearthglow have stand-in banners for now and Northstar Reindeer has none (it shows a plain colour) until the painted art is saved there. Never rename a theme key once players own it.
- In test mode every tester has a pretend wallet of 20,000 snowflakes kept in memory. Nothing touches real balances or themes. `$cs reset` refills it.
- Live mode charges snowflakes and grants the crate column or the theme in one database transaction.
- If the Wintersday cog is loaded, this cog takes over its `xmasshop`/`$cs` shop too. Wintersday's `$combine` (puzzle pieces into the class) is left alone; with no puzzles on sale it only matters to players who still hold old pieces.

`shelf.py` draws the shelf for the grid and the calendar. `boss/art.py` draws the Krampus tracker. `common.py` holds the play rules and reward icons. `fonts.py` loads the fonts: Mountains of Christmas for the shelf headers and team names, Grenze Gotisch for the Krampus banner and stamp (both in `assets/christmas/fonts` with their licences), and the bot's own Cinzel and Lato for everything else. A missing holiday font falls back to Cinzel.

## Who can play

Only members with one of these roles, in one channel, for now:

- Roles: `1403144000092901486`, `1473365563932807231`, `1404858099268849816`
- Channel: `1476899636429197412`

Everyone else sees a message saying the event is limited to testers. GM commands are not gated by role, but `presents open` and `krampus finale` only run in the event channel, because players can only press their buttons there.

## How players affect Krampus

- Opening a present deals **25** damage. Claiming a calendar day deals **40** damage.
- A player joins the smaller team the first time they act, including their first finale strike. For the top active players, run `krampus assign` so they are split on purpose. Assigning only moves the players you list.
- Each player's damage is capped at 300 per UTC day. Extra damage is not counted.
- Season damage wears Krampus down to the weak point (15,000) and no further, so the finale always has health to fight. Damage past that point still counts for the team.
- **Krampus shards** come from golden presents. Each one adds 10% to that player's finale strikes, up to 50%.
- In the finale, players press **Strike** (100 to 300 damage, 30 second cooldown). The team with the most finale damage wins. A tie goes to the team with more season damage.

Other cogs can add player actions with `bot.get_cog("ChristmasBoss").record_action(user_id, amount)`.

## Commands

| Command | Who | What it does |
|---|---|---|
| `presents`, `presents open`, `presents close` | anyone / GM | Shelf status, put a fresh shelf out, take it down. |
| `calendar` (`cal`, `advent`), `calendarreset` | players / test | Your advent shelf. Reset clears your own claims (test mode). |
| `calendarday [n]`, `calendargrants` | GM test | Pretend it is day n. Show what would have been granted. |
| `krampus` | anyone | The tracker: health, phase, and team standings. |
| `krampus top` (`lb`, `leaderboard`) | anyone | Leaderboard embed: team totals, top 10 damage dealers (season, or finale once it starts), your own rank, and the top 3 present openers and golden finders. Players are tagged but not pinged. |
| `krampus assign @a @b ...` | GM | Snake-draft the listed players into two teams. Most active first. |
| `krampus damage <amount> @player` | GM | Add damage, subject to the daily cap. |
| `krampus finale` | GM | Start the final fight once Krampus is vulnerable. |
| `krampus rewards` | GM | Show who would win and receive what. |
| `krampus nextday`, `krampus reset` | GM test | Move the test clock on a day, or start Krampus over. |
| `krampus weaken` | GM test | Drop Krampus to his weak point, so the finale can be tested without 45,000 damage. |
| `cs`, `cs buy <number> [amount]` | players | The Christmas shop, and buying by number. The shop also has a buy menu. |
| `cs preview <number>` | players | Try a Christmas theme on your own card. Nothing is bought, granted or equipped. |
| `cs reset`, `cs log` | test / GM test | Refill your test wallet. Show recent test purchases. |

The cog loads at boot from `EXTRA_COGS` in `utils/boot_cogs.py`, or right away with `$load christmasevent`. If the old Wintersday cog is loaded, this cog takes over its `calendar` command; Wintersday's other commands keep working.

## Art

Everything lives in `assets/christmas`. A missing file falls back to a drawn stand-in, so nothing crashes.

- `shelf_background.png` (900×990): the window, shelves, and lights. Shelf heights are in `PLANK_TOPS` in `shelf.py`. Re-measure them if the art changes.
- `presents/`: closed red, closed gold, locked, and the open boxes (coal, snow, crate, ornament, gold). `day25.png` is the golden day 25 present (built from `closed_gold.png` with a star topper and sparkles); replace it with painted art any time.
- `krampus/`: the normal and vulnerable Krampus, and `tracker_background.png` (900×420).
- `rewards/`: snowflake, Pet XP Potion, and the crate tiers. These are the thumbnails on reward messages.
- `doors/`: the door set. Not used.

`shelf.export_assets()` writes `shelf_template.png` and `shelf_slots.json` from the current background. It never touches the background itself.

## Rewards

Test mode is on. Nothing is granted. Each reward is logged, and `calendargrants` shows the log.

## Before it ships

- Set `TEST_MODE = False` in `common.py`, then wire the grants in `presents`, `calendar`, and `boss`.
- State is in memory, so a restart clears the shelf, the calendar claims, and Krampus. Those need tables before launch.
- In `config.toml`, load `cogs.christmasevent`. Do not load `cogs.wintersday` at the same time, because its `calendar` command clashes with this one.
- The finale numbers (health, strike damage, cooldown) are first guesses. Check them against real player counts.
