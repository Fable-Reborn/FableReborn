# Christmas event

One loadable cog with three parts that share a holiday shelf:

- **Present shelf** (`presents/`): every player has their own shelf of 25 presents (`$presents`). They can open one an hour, and some reveals are rare golden ones. When their last present is opened, a fresh shelf goes out for them.
- **Advent calendar** (`calendar/`): the same 25 days for everyone, unlocking at 00:00 UTC. Day 25 and some other days are a pick between two gifts.

## Advent calendar rules

- `LAUNCH_DAY` in `calendar/logic.py` is the December day the calendar goes live. Days before it are shown as missed and nobody can open them.
- Catch-up covers only the days from launch to today. The button opens the earliest waiting day first.
- A player who opens every day from launch to day 25 gets the **Advent Keeper bonus** once (`COMPLETION_BONUS`: 1 Legendary crate and 500 snowflakes).
- On the shelf, today's present has a gold glow with twinkles, and catch-up days have a blue glow. Locked days are dimmed and slightly smaller. Pick-a-gift days carry a gold rosette. Day 25 is a larger golden present. Each present has a paper tag with its day.
- The button says what it does: "Open Day 6 (2 more waiting)", or "Next gift in 5h 12m" while greyed out.
- **Krampus** (`boss/`): a boss that wears down over the season, then fights the two teams in a finale.
- **Christmas shop** (`shop/`): `$cs` sells crates, a reset potion token and three Christmas profile themes for snowflakes, and has a coal exchange. It replaces the old Wintersday shop and does not sell the Christmas class (no puzzle pieces).
- **GM tools** (`gm.py`): give players calendar days they missed, and make up for bugs.

## Christmas shop

| # | Item | Snowflakes |
|---|---|---|
| 1-5 | Uncommon, Rare, Magic, Legendary, Divine crate | 700, 1,300, 2,000, 5,700, 8,000 |
| 6 | Mystery crate | 1,500 |
| 7 | Reset potion token | 2,000 |
| 8 | Hearthglow theme (`hearthglow`) | 2,500 |
| 9 | Northstar Reindeer theme (`northstar`) | 2,500 |
| 10 | Krampusnacht theme (`krampusnacht`) | 4,000 |
| 11 | Krampus Shard (coal exchange) | 5 coal |
| 12 | Snowflake Bundle, 150 snowflakes (coal exchange) | 3 coal |

- Prices and items are in `shop/logic.py`. Crates and potions can be bought up to 25 at a time; each theme once.
- Themes are event themes in `cogs/profile/themes.py` (`EVENT_THEMES`), shown in `$prpg themes` once bought. Their banners are `assets/profile_themes/<key>.png` (1660×554; the title is drawn over the left side). Krampusnacht and Hearthglow have stand-in banners for now and Northstar Reindeer has none (it shows a plain colour) until the painted art is saved there. Never rename a theme key once players own it.
- **Coal exchange.** Coal comes from present-shelf reveals. Shards bought with coal stop at 3 per player (`SHARD_LIMIT`; golden-present shards count toward it). The coal is taken before anything waits, so a double press can't spend it twice. If the trade fails, the coal is given back. Over a season a casual player earns about 4 coal, a regular about 18, and a grinder about 55 (about 2,700 snowflakes if it all goes on bundles).
- In test mode every tester has a pretend wallet of 20,000 snowflakes kept in memory. Nothing touches real balances or themes. `$cs reset` refills it.
- Live mode charges snowflakes and grants the crate column or the theme in one database transaction.
- If the Wintersday cog is loaded, this cog takes over its `xmasshop`/`$cs` shop too. Wintersday's `$combine` (puzzle pieces into the class) is left alone; with no puzzles on sale it only matters to players who still hold old pieces.

`shelf.py` draws the shelf for the grid and the calendar. `boss/art.py` draws the Krampus tracker. `common.py` holds the play rules and reward icons. `fonts.py` loads the fonts: Mountains of Christmas for the shelf headers and team names, Grenze Gotisch for the Krampus banner and stamp (both in `assets/christmas/fonts` with their licences), and the bot's own Cinzel and Lato for everything else. A missing holiday font falls back to Cinzel.

## Who can play

Everyone with a character, in any channel where the bot answers commands. A player with no character is told to make one first, and nothing is used up (no present, no calendar day, no coal).

The gate is in `common.py`. To limit the event to a channel or to roles again, set `PLAY_CHANNEL_ID` and `PLAYER_ROLE_IDS`. The booster role ids are kept in a comment there. Through `$alt`, a main who passes the gate can play their linked alt even if the alt doesn't.

## Alts and personal boards

- An alt is its own player. It has its own calendar, present shelf, hourly cooldown, coal, strike cooldown and shop wallet. A main plays it with `$alt <command>`.
- **An alt is always on its main's team** (and a main on its alt's, if the alt played first). The link comes from `alt_links`, read when a player first joins a team. Players who were linked after they had both joined keep the teams they have.
- `$cal`, `$presents` and `$cs` are personal boards. They act for whoever the board belongs to. Only the owner can press them, plus the main who opened them through `$alt`. Anyone else gets "This … belongs to someone else". Nothing is opened, claimed or bought for anyone.
- Buttons are pressed by the main, so each board remembers whose it is. Commands work through `$alt` too: `$alt presents pick <number>`, `$alt krampus strike`, `$alt cs buy <number>`. The command and the button share the same cooldown.
- Each shelf has a number that goes up when it restocks. Buttons on an old shelf are refused, so they can't open presents on the new one.

## How players affect Krampus

- Opening a present deals **25** damage. Claiming a calendar day deals **40** damage.
- A player joins a team the first time they open a calendar gift or a present, or with their first finale strike. The gift tells them which team they joined. An alt joins its main's team. `$krampus` shows a player's team and their season damage, but doesn't join them to a team.
- New players go to the team with **less activity**, counted the same way as Krampus's health: a third per day played, up to a full regular. A tie goes to the team with fewer players. So a team that picks up drop-ins also picks up more new players, and the teams stay evenly matched. For the top active players, run `krampus assign` so they are split on purpose. Assigning only moves the players you list.
- Each player's damage is capped at 300 per UTC day. Extra damage is not counted.
- **Krampus scales to the players.** A *regular* is a player who has hit him on 3 different days. A player counts as a third of a regular for each day they play, until they are a full one. So someone who visits once adds only a third, and his health grows smoothly from day one. Each regular adds 2,000 to the season health and 4,000 to the finale health. The minimums are 15,000 and 10,000. His bar is the finale health, with the season health on top of it. Early in December the bar grows as players join ("growing stronger"). Then it falls.
- Season damage wears him down to the weak point and no further, so the finale always has health to fight. Damage past that point still counts for the team. Once he is weakened he stays weakened, even if new players join.
- **Krampus shards** come from golden presents (about 10% of presents, half of them shards) and the coal exchange. Each one adds 20% to that player's finale strikes, up to 60%.
- In the finale, players press **Strike** (100 to 300 damage, 30 second cooldown). The finale lasts **30 minutes**. If time runs out first, Krampus **escapes**. Either way, the team with the most finale damage wins. A tie goes to the team with more season damage.
- When the finale ends:
  - Every player who struck gets 500 snowflakes, plus 500 more if Krampus was defeated rather than escaping.
  - Members of the winning team who struck or were regulars get 1,000 snowflakes.
  - The whole winning team gets a **Krampus egg** (`WINNER_REWARD`), which hatches in 36 hours. See *The Krampus pet* below.
  - Players active on 15 or more days get a Legendary crate (`DEVOTED_REWARD`).
  - The payout is marked done and saved before anything is granted, so it can never run twice, not even after a restart.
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

### Team balance with alts

A simulation of 30 to 500 players, with 0%, 20% and 40% of mains having an alt that plays alongside them, 20 runs each. Grinders are the most likely to have one.

| Players | Gap in season damage | Gap in finale damage | Wins (team A/B) |
|---|---|---|---|
| 30 | 9–15% | 11–16% | about even |
| 120 | 4–5% | 6–7% | about even |
| 500 | 2% | 2–4% | about even |

Alts didn't tip the balance: the weaker-team rule counts the alt's activity like anyone else's, so the next new players go to the other team. A main and their alt were never split. When the 10 grinders and their alts all joined first, the gap was still under 6%.

Other cogs can add player actions with `bot.get_cog("ChristmasBoss").record_action(user_id, amount)`.

## Commands

| Command | Who | What it does |
|---|---|---|
| `presents` (`present`, `shelf`) | players | Your own present shelf, with a button per present. Use `$alt presents` for your alt. |
| `presents pick <number>` (`open`) | players | Open a present by its number. Use `$alt presents pick <number>` for your alt. |
| `calendar` (`cal`, `advent`) | players | Your advent shelf. |
| `krampus` | anyone | The tracker: health, phase, team standings, and your own team. |
| `krampus strike` (`hit`) | players | Strike during the finale. Same as the button. Use `$alt krampus strike` for your alt. |
| `krampus top` (`lb`, `leaderboard`) | anyone | Leaderboard embed: team totals, top 10 damage dealers (season, or finale once it starts), your own rank, and the top 3 present openers and golden finders. Players are tagged but not pinged. |
| `cs`, `cs buy <number> [amount]` | players | The Christmas shop and coal exchange, and buying by number. The shop also has a buy menu. |
| `cs preview <number>` | players | Try a Christmas theme on your own card. Nothing is bought, granted or equipped. |
| `calendargift @player missed` (`calgift`) | GM | Give every open day the player hasn't claimed. Or name days: `calgift @p "6 7 9:2"` (`9:2` is the second option on a pick day). Paid like a normal claim, including the full-calendar bonus, but it doesn't hit Krampus. Future days can't be given. |
| `eventgift @player <reward> <amount> [why]` (`xmasgift`) | GM | Make up for a bug. Rewards: snowflakes, coal, shard, potion, krampus (a Krampus egg, one at a time), or a crate tier (common, uncommon, rare, magic, legendary, fortune, divine, mystery). Each has a per-gift maximum as a typo guard. |
| `eventgifts` | GM | The last 15 GM gifts since the bot started. Every gift is also in the bot log, and gifted calendar days are saved with `source = 'gm:<gm id>'`. |
| `krampus assign @a @b ...` | GM | Snake-draft the listed players into two teams. Most active first. |
| `krampus damage <amount> @player` | GM | Add damage, subject to the daily cap. |
| `krampus finale` | GM | Start the 30-minute final fight once Krampus is vulnerable, in the channel you run it in. It ends by itself when time runs out. |
| `krampus rewards` | GM | Show who would win and receive what, including finale snowflakes, devoted players and how many regulars Krampus is scaled to. |
| `calendarreset`, `calendarday [n]`, `calendargrants`, `krampus nextday`, `krampus reset`, `krampus weaken`, `cs reset`, `cs log` | test mode only | Test tools. In live mode they say "Only available in test mode" and change nothing. |

The cog loads at boot from `EXTRA_COGS` in `utils/boot_cogs.py`, or right away with `$load christmasevent`. If the old Wintersday cog is loaded, this cog takes over its `calendar` command; Wintersday's other commands keep working.

## Art

Everything lives in `assets/christmas`. A missing file falls back to a drawn stand-in, so nothing crashes.

- `shelf_background.png` (900×990): the window, shelves, and lights. Shelf heights are in `PLANK_TOPS` in `shelf.py`. Re-measure them if the art changes.
- `presents/`: closed red, closed gold, locked, and the open boxes (coal, snow, crate, ornament, gold). `day25.png` is the golden day 25 present (built from `closed_gold.png` with a star topper and sparkles); replace it with painted art any time.
- `krampus/`: the normal and vulnerable Krampus, and `tracker_background.png` (900×420).
- `rewards/`: snowflake, Pet XP Potion, and the crate tiers. These are the thumbnails on reward messages.
- `doors/`: the door set. Not used.

`shelf.export_assets()` writes `shelf_template.png` and `shelf_slots.json` from the current background. It never touches the background itself.

## Rewards and saved progress

Live mode is on (`TEST_MODE = False` in `common.py`). Rewards are real:

- **Calendar:** each day's gift. Pet XP Potions are 1 per potion day (days 5, 9, 12, 16, 19 and 22, plus an option on day 7), because a potion is worth 1,200 dragoncoins in the premium shop.
- **Presents:** 100 snowflakes or an Uncommon crate. Golden presents (about 1 in 10) hold a Krampus shard half the time; otherwise a Fortune, Divine or Legendary crate, a third each. Coal and ornaments are kept on the shelf. Shards go to Krampus.
- **Finale:** snowflakes, a Krampus egg for the winning team, and a Legendary crate for devoted players.

Snowflakes and crates are `profile` columns; potions go to `user_consumables` like the premium shop. Each payout and the progress it belongs to are written in one transaction, so a failure leaves nothing half done.

Tables are created by the cog on load (`store.py`):

- `christmas_calendar_claims`: one row per claimed day; day 0 is the full-calendar bonus. The primary key means a day can never be paid twice, even after a restart.
- `christmas_presents`: one row per player (shelf, cooldown, coal, counts).
- `christmas_event_state`: Krampus (teams, damage, shards, phase, finale end time). Saved every 30 seconds when something changed, and on unload. A restart during the finale puts the timer back.

## The Krampus pet

**Krampus, The Yuletide Terror [Event]** is in `monsters.json` at level 10. It is not public, so it never turns up in the wild.

- Stats: 1,800 HP, 1,900 attack, 1,450 defense, Dark. That is 5,150 in all: the level 10 average (about 3,430) plus 50%, leaning toward attack. Like any egg, it also gets a rolled IV of up to 200 more points.
- Its picture is `assets/christmas/krampus/krampus_pet.png`, served from GitHub's raw URL on `main`. Until that file is pushed, the picture is blank.
- GMs can give one with `$eventgift @player krampus 1`.

## Going live

1. Deploy, then `$gitpull` and `$reload christmasevent` (or restart). It is already in `EXTRA_COGS` in `utils/boot_cogs.py`, so it loads at boot. The tables are created on load.
2. Don't load `cogs.wintersday` alongside it unless you want its other commands: this cog takes over `calendar` and the shop either way.
3. `$gmevent christmas on` so adventures pay snowflakes.
4. If the themes don't show in `$prpg themes`, `$reload profile`.
5. Around Dec 22–23, check `$krampus`. Once he is vulnerable, run `$krampus finale` in the channel where it should be fought.
6. For players who missed days through a bug or outage, use `$calendargift @player missed`.
