# Christmas event

One loadable cog with three parts that share a holiday shelf:

- **Present shelf** (`presents/`): 25 presents on the shelf, one open per player per hour, with rare golden reveals. A GM puts the first shelf out; after that a fresh shelf goes out by itself whenever the last present is opened.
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
- A player joins a team the first time they open a calendar gift or a present, or with their first finale strike. The gift tells them which team they joined. `$krampus` shows a player's team and their season damage, but doesn't join them to a team.
- New players go to the team with **less activity**, counted the same way as Krampus's health: a third per day played, up to a full regular. A tie goes to the team with fewer players. So a team that picks up drop-ins also picks up more new players, and the teams stay evenly matched. For the top active players, run `krampus assign` so they are split on purpose. Assigning only moves the players you list.
- Each player's damage is capped at 300 per UTC day. Extra damage is not counted.
- **Krampus scales to the players.** A *regular* is a player who has hit him on 3 different days. A player counts as a third of a regular for each day they play, until they are a full one. So someone who visits once adds only a third, and his health grows smoothly from day one. Each regular adds 2,000 to the season health and 4,000 to the finale health. The minimums are 15,000 and 10,000. His bar is the finale health, with the season health on top of it. Early in December the bar grows as players join ("growing stronger"). Then it falls.
- Season damage wears him down to the weak point and no further, so the finale always has health to fight. Damage past that point still counts for the team. Once he is weakened he stays weakened, even if new players join.
- **Krampus shards** come from golden presents (10% of presents, half of them shards). Each one adds 20% to that player's finale strikes, up to 60%.
- In the finale, players press **Strike** (100 to 300 damage, 30 second cooldown). The finale lasts **30 minutes**. If time runs out first, Krampus **escapes**. Either way, the team with the most finale damage wins. A tie goes to the team with more season damage.
- When the finale ends:
  - Every player who struck gets 500 snowflakes, plus 500 more if Krampus was defeated rather than escaping.
  - Members of the winning team who struck or were regulars get 1,000 snowflakes.
  - The whole winning team gets the Krampus pet.
  - Players active on 15 or more days get the devoted crate.
- All of these numbers are at the top of `boss/logic.py`.

### Expected pace

A simulated season (Dec 5–25) with a realistic mix of players: 30% drop-ins, 35% casual, 25% regular and 10% grinders. It uses the real rules.

| Players | Weak point reached | Finale |
|---|---|---|
| 30 | Dec 21–22 | Defeated in 12–18 min (escaped once in 5 runs) |
| 120 | Dec 21–22 | Defeated in 15–18 min |
| 500 | Dec 22 | Defeated in 16–20 min |

Krampus reaches his weak point on about the same day at any size, so the finale can be planned for around Dec 23. If fewer people turn up for the finale, he escapes.

Snowflakes per player over the season (120 players):

| Player | Event (calendar, presents, finale) | Adventures (Wintersday flag on) | Total |
|---|---|---|---|
| Casual | ~3,900 | ~3,000 | ~6,800 |
| Regular | ~7,000 | ~10,000 | ~17,000 |
| Grinder (time booster) | ~15,300 | ~33,800 | ~49,000 |

All three themes together cost 9,000.

Other cogs can add player actions with `bot.get_cog("ChristmasBoss").record_action(user_id, amount)`.

## Commands

| Command | Who | What it does |
|---|---|---|
| `presents`, `presents open`, `presents close` | anyone / GM | Shelf status. Put the first shelf out (it restocks itself after that). Take it down and stop restocking. |
| `calendar` (`cal`, `advent`), `calendarreset` | players / test | Your advent shelf. Reset clears your own claims (test mode). |
| `calendarday [n]`, `calendargrants` | GM test | Pretend it is day n. Show what would have been granted. |
| `krampus` | anyone | The tracker: health, phase, team standings, and your own team. |
| `krampus top` (`lb`, `leaderboard`) | anyone | Leaderboard embed: team totals, top 10 damage dealers (season, or finale once it starts), your own rank, and the top 3 present openers and golden finders. Players are tagged but not pinged. |
| `krampus assign @a @b ...` | GM | Snake-draft the listed players into two teams. Most active first. |
| `krampus damage <amount> @player` | GM | Add damage, subject to the daily cap. |
| `krampus finale` | GM | Start the 30-minute final fight once Krampus is vulnerable. It ends by itself when time runs out. |
| `krampus rewards` | GM | Show who would win and receive what, including finale snowflakes, devoted players and how many regulars Krampus is scaled to. |
| `krampus nextday`, `krampus reset` | GM test | Move the test clock on a day, or start Krampus over. |
| `krampus weaken` | GM test | Drop Krampus to his weak point, so the finale can be tested without a season of damage. |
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
- Turn on the Wintersday flag (`$gmevent christmas on`) so adventures pay snowflakes too.
- A restart during the finale loses its 30-minute timer along with the rest of the in-memory state.
