# Christmas event

One loadable cog:

- **Advent shelf** (`calendar/`, `$cal`): every player's own shelf of 25 presents, one a day. Each day unlocks at 00:00 UTC and holds the same gift for everyone. Some days are a pick between two gifts. Every present also rolls a surprise: it may turn out **golden** or come with **coal** (see below). Opening a present hits Krampus for the player's team.
- **Krampus** (`boss/`): a boss that wears down over the season, then fights the two teams in a finale that plays itself, like the legendary raid. An hourly status post in the event channel shows how he's doing.
- **Elf Hunt** (`elfhunt/`, `$elfhunt`): each player's own 5×5 board of presents with 3 elves hiding in them, and sometimes Santa. Its own on/off switch.
- **Activity snowflakes** (`activity.py`): a little extra for adventures, PvE wins, tower floors and the ice dragon. Adventures pay every time; the rest stops at 300 a day.
- **Christmas shop** (`shop/`): `$cs` sells crates, a reset potion token and three Christmas profile themes for snowflakes, and has a coal exchange. It replaces the old Wintersday shop and does not sell the Christmas class (no puzzle pieces).
- **GM tools** (`gm.py`): give players calendar days they missed, and make up for bugs.

## Advent calendar rules

- `LAUNCH_DAY` in `calendar/logic.py` is the first December day anyone can open (now 1, so every day counts). Days before it would be shown as missed.
- **First open:** a player's very first press of **Open** hands out every single-gift day they missed, today included, in one go, with one summary. Each day still rolls its own surprise. Pick days stay on the shelf so the player still chooses. Krampus damage from it is capped at 300 for that day like any other.
- After that, catch-up is one day per press. The button opens the earliest waiting day first.
- A player who opens every day from launch to day 25 gets the **Advent Keeper bonus** once (`COMPLETION_BONUS`: 1 Legendary crate and 500 snowflakes).
- On the shelf, today's present has a gold glow with twinkles, and catch-up days have a blue glow. Locked days are dimmed and slightly smaller. Pick-a-gift days carry a gold rosette. Day 25 is a larger golden present. Each present has a paper tag with its day.
- The button says what it does: "Open Day 6 (2 more waiting)", or "Next gift in 5h 12m" while greyed out.

## Surprises in each present

Every present rolls once, on top of the day's gift (`calendar/extras.py`):

- **10% golden.** Half of golden presents hold a **Krampus shard**. The rest hold a **Fortune, Divine or Legendary crate**, a third each. Golden presents show as gold boxes on the shelf and count for the leaderboard.
- **35% coal**, for the shop's coal exchange.
- Otherwise it's just the gift.

The surprise is saved with the claim. Missed days opened later, and days given by a GM, roll the same way. Over a full calendar a player finds about 2 golden presents and 7 coal.

## Christmas shop

| # | Item | Snowflakes |
|---|---|---|
| 1-5 | Uncommon, Rare, Magic, Legendary, Divine crate | 175, 325, 500, 1,425, 2,000 (all crates 75% off: were 700, 1,300, 2,000, 5,700, 8,000) |
| 6 | Mystery crate | 375 (75% off: was 1,500) |
| 7 | Reset potion token | 2,000 |
| 8 | Hearthglow theme (`hearthglow`) | 2,500 |
| 9 | Northstar Reindeer theme (`northstar`) | 2,500 |
| 10 | Krampusnacht theme (`krampusnacht`) | 4,000 |
| 11 | Krampus Shard (coal exchange) | 5 coal |
| 12 | Snowflake Bundle, 150 snowflakes (coal exchange) | 3 coal |

- Prices and items are in `shop/logic.py`. Crates and potions can be bought up to 25 at a time; each theme once.
- Themes are event themes in `cogs/profile/themes.py` (`EVENT_THEMES`), shown in `$prpg themes` once bought. Their banners are `assets/profile_themes/<key>.png` (1660×554; the title is drawn over the left side). Krampusnacht and Hearthglow have stand-in banners for now and Northstar Reindeer has none (it shows a plain colour) until the painted art is saved there. Never rename a theme key once players own it.
- **Coal exchange.** Coal comes with some advent presents, about 7 over a full calendar. Shards bought with coal stop at 3 per player (`SHARD_LIMIT`; golden-present shards count toward it). The coal is set aside before anything waits, so a double press can't spend it twice, and the database only takes it if the player really has it. If the trade fails, the coal is given back.
- In test mode every tester has a pretend wallet of 20,000 snowflakes kept in memory. Nothing touches real balances or themes. `$cs reset` refills it.
- Live mode charges snowflakes and grants the crate column or the theme in one database transaction.
- If the Wintersday cog is loaded, this cog takes over its `xmasshop`/`$cs` shop too. Wintersday's `$combine` (puzzle pieces into the class) is left alone; with no puzzles on sale it only matters to players who still hold old pieces.

`shelf.py` draws the advent shelf. `boss/art.py` draws the Krampus tracker. `common.py` holds the play rules and reward icons. `fonts.py` loads the fonts: Mountains of Christmas for the shelf headers and team names, Grenze Gotisch for the Krampus banner and stamp (both in `assets/christmas/fonts` with their licences), and the bot's own Cinzel and Lato for everything else. A missing holiday font falls back to Cinzel.

## Who can play

Everyone with a character, in any channel where the bot answers commands. A player with no character is told to make one first, and nothing is used up (the day stays unopened).

The gate is in `common.py`. To limit the event to a channel or to roles again, set `PLAY_CHANNEL_ID` and `PLAYER_ROLE_IDS`. The booster role ids are kept in a comment there. Through `$alt`, a main who passes the gate can play their linked alt even if the alt doesn't.

## Alts and personal boards

- An alt is its own player. It has its own advent shelf, coal, finale spot, devoted crate, activity cap and shop wallet. A main plays it with `$alt <command>`.
- **An alt is always on its main's team** (and a main on its alt's, if the alt played first). The link comes from `alt_links`, read when a player first joins a team. Players who were linked after they had both joined keep the teams they have.
- `$cal` and `$cs` are personal boards. They act for whoever the board belongs to. Only the owner can press them, plus the main who opened them through `$alt`. Anyone else gets "This … belongs to someone else". Nothing is opened, claimed or bought for anyone.
- Buttons are pressed by the main, so each board remembers whose it is. Commands work through `$alt` too: `$alt cal`, `$alt krampus join`, `$alt krampus claim`, `$alt cs buy <number>`. The finale's Join button always joins whoever pressed it, so an alt joins with `$alt krampus join`.

## How players affect Krampus

- Opening an advent present deals **150** damage (`CALENDAR_DAMAGE` in `common.py`). It's the only season damage, so it was set by simulation so Krampus weakens around Dec 21.
- A player joins a team the first time they open an advent present, or when they join the finale. The gift tells them which team they joined. An alt joins its main's team. `$krampus` shows a player's team and their season damage, but doesn't join them to a team.
- New players go to the team with **less activity**, counted the same way as Krampus's health: a third per day played, up to a full regular. A tie goes to the team with fewer players. So a team that picks up drop-ins also picks up more new players, and the teams stay evenly matched. For the top active players, run `krampus assign` so they are split on purpose. Assigning only moves the players you list.
- Each player's damage is capped at 300 per UTC day. Extra damage is not counted.
- **Krampus scales to the players.** A *regular* is a player who has hit him on 3 different days. A player counts as a third of a regular for each day they play, until they are a full one. So someone who visits once adds only a third, and his health grows smoothly from day one. Each regular adds 2,000 to the season health and 1,800 to the finale health. The minimums are 15,000 and 8,000. His bar is the finale health, with the season health on top of it. Early in December the bar grows as players join ("growing stronger"). Then it falls.
- Season damage wears him down to the weak point and no further, so the finale always has health to fight. Damage past that point still counts for the team. Once he is weakened he stays weakened, even if new players join.
- **Krampus shards** come from golden presents (about 1 in 20 presents) and the coal exchange. Each one adds 20% to that player's finale strikes, up to 60%.
- The moment he is weakened, the status channel says so.
- **The finale plays itself**, like the legendary raid:
  1. A GM runs `$krampus finale` once he is vulnerable. The bot posts in the status channel and pings the **Fablers** role. **Everyone on a team is in the fight automatically.** For **15 minutes**, players not on a team yet can press **Join the fight** (or `$krampus join`, `$alt krampus join` for alts) to get on one and fight. Joining needs a character.
  - His finale health is set when the gathering opens: **3,300 per fighter** (`FINALE_HP_PER_FIGHTER`), counting each team as if it were as big as the largest one (see the rally below). Late joiners raise it the same way. Simulated with real shard counts, he falls around round 16 or 17.
  - **Outnumbered rally:** when the fight starts, a smaller team's strikes are scaled up by (largest team ÷ its size). At 27 vs 21 the smaller team strikes 29% harder. So head count doesn't decide the winner: shards and luck do. The fight posts say which team is outnumbered and by how much. Simulated at 27 vs 21 with the same shards on both sides, each team wins about half the time, and the lead changes hands in about 60% of fights.
  2. Then **20 rounds**, one every **20 seconds** (about 7 minutes). Every fighter strikes each round for 100 to 300 damage, plus their shard bonus. Nobody has to click anything.
  3. Each round Krampus **chains** 10% of the fighters (at least one). They sit out the next round ("stuffed in the sack").
  - **Round events** (1 round in 6): 🔔 Bell Toll (everyone +25% this round), 🌨️ Blizzard (everyone −25%), 🎒 Sack Grab (twice as many chained), 📜 Naughty List (the top hitter of *each* team is chained), ✨ Christmas Miracle (everyone in the sack fights this round). They treat both teams the same; simulated over 3,000 fights they don't change who wins or how long he lasts.
  - **The live post tells a story**: a line of action each round (`boss/flavor.py`), Krampus taunts at 75/50/25/10% health, the round's top hit named (🍭 Candy Cane Crit, 💎 Shard-Forged Strike, 🎁 Gift-Wrapped Haymaker), a tug-of-war bar with who's leading, and the health bar going green, gold, then red. The final blow (or his escape) gets its own message before the results. All words only: nothing in `flavor.py` changes damage.
  4. One live post is edited each round: HP, finale damage per team, the last rounds and who is in chains.
  5. If he isn't down after round 20, he **escapes**. Either way the team with the most finale damage wins. A tie goes to the team with more season damage.
- A restart during the finale picks up where it stopped: the gathering keeps its end time, and the fight continues from the round it was on.
- When the finale ends:
  - Every fighter who dealt damage gets 500 snowflakes, plus 500 more if Krampus was defeated rather than escaping.
  - Members of the winning team who were regulars (3+ days) get 1,000 snowflakes. One-off visitors fight but don't get this bonus.
  - The whole winning team gets a **Krampus egg** (`WINNER_REWARD`), which hatches in 36 hours. See *The Krampus pet* below.
  - Players active on 15 or more days pick a **Legendary, Fortune or Divine crate** with `$krampus claim` (`DEVOTED_CHOICES`). The pick is saved in the database, so it can only happen once.
  - The payout is marked done and saved before anything is granted, so it can never run twice, not even after a restart.
- All of these numbers are at the top of `boss/logic.py`.

### Expected pace

A simulated season (Dec 5–25), one present a day with catch-up, with a realistic mix of players: 30% drop-ins, 35% casual, 25% regular and 10% grinders, some with alts. It uses the real rules.

Finale columns below are from before auto-join, when players had to press Join. With everyone on a team fighting, he falls in round 15 or 16.

| Players | Weak point reached | Finale, 70% of casual+ players join | 50% join | 30% join |
|---|---|---|---|---|
| 30 | Dec 20–21 | Defeated in rounds 12–19 | Escaped 3 of 6 | Escaped |
| 120 | Dec 20–21 | Defeated in rounds 14–15 | Escaped 2 of 6 | Escaped |
| 500 | Dec 21 | Defeated in rounds 14–15 | Escaped 2 of 6 | Escaped |

Krampus reaches his weak point on about the same day at any size, so the finale can be planned for Dec 22–23. A good turnout wins with a few rounds to spare, half the usual crowd is a coin flip, and a poor turnout loses. The gap between the teams' season damage stayed around 1–2%.

Event snowflakes per player: up to about 2,250 from a full calendar (including the Advent Keeper bonus), about 300 from trading coal, 500 to 2,000 from the finale, and activity snowflakes (below). All three themes together cost 9,000; a Legendary crate costs 1,425 and a Divine crate 2,000 (75% off).

## Activity snowflakes

While the Wintersday flag is on (`$gmevent christmas on`), the rest of the game pays a small nudge (`activity.py`):

| Activity | Snowflakes |
|---|---|
| Adventure | 5 per level (a level 30 adventure: 150), **not capped** |
| PvE battle won | 10 |
| Battle tower floor cleared | 30 |
| Ice dragon win | Each party member gets a fifth of the stage's old reward: 35, 60, 120, 180 or 300 |

Adventures pay for every completed adventure and don't count toward the cap. A level N adventure takes N hours (before speed-ups), so the pay per hour is the same at every level: running many short adventures earns no more than one long one. With every speed-up (the 25% time cut everyone has and a time booster), that's at most about 13 snowflakes an hour, about 320 a day for someone who sends adventures around the clock. A failed adventure pays nothing.

PvE, the tower and the ice dragon together stop at **300 per player per UTC day**, kept in the database (`christmas_activity`), so restarts can't reset it. A small note tells the player what they got and how much of today's 300 is used. A dragon kill reported twice by two code paths pays once.

Over 21 days that's about 1,400 for a casual player, 4,200 for a regular and 6,300 for a grinder (the cap). Without the cap, at the old adventure rate (20–30 per level), a grinder would make about 47,000. The adventure cog calls this cog when it's loaded; without it, adventures pay the old rate.

### Team balance with alts

A simulation of 30 to 500 players, with 0%, 20% and 40% of mains having an alt that plays alongside them, 20 runs each. Grinders are the most likely to have one.

| Players | Gap in season damage | Gap in finale damage | Wins (team A/B) |
|---|---|---|---|
| 30 | 9–15% | 11–16% | about even |
| 120 | 4–5% | 6–7% | about even |
| 500 | 2% | 2–4% | about even |

Alts didn't tip the balance: the weaker-team rule counts the alt's activity like anyone else's, so the next new players go to the other team. A main and their alt were never split. When the 10 grinders and their alts all joined first, the gap was still under 6%.

Other cogs can add player actions with `bot.get_cog("ChristmasBoss").record_action(user_id, amount)`.

## Elf Hunt

`$elfhunt` (`$elves`) shows the player's own board: 25 red present buttons, 5 to a row.

- Each board hides **3 elves**. On **4%** of boards **Santa** hides in one of the other presents.
- One pick opens one present. An empty present turns grey and shows **how many elves are in the 8 presents around it**, so later picks can be worked out instead of guessed.
- Picks: **one every 10 minutes**, up to **6 saved**, at most **18 a day** (resets at 00:00 UTC).
- The board stays until all 3 elves are found. Then a fresh one is dealt.
- Rewards: an empty present 1–3 snowflakes, an elf **15**, clearing the board **+40**, Santa a **Legendary crate + 150 snowflakes**. Santa finds are announced in the status channel.
- `$elfhunt top` lists the most elves found and everyone who found Santa.
- GMs open and close it with `$elfhunt open` / `$elfhunt close` (saved across restarts). It starts closed.
- Built for phones: each button is one emoji or one digit, and the stats are short lines, not side-by-side fields.
- **Prizes at the end.** A GM runs `$elfhunt award` once when the hunt ends. It closes the hunt for good, freezes the top 10 and posts them in the status channel (winners are pinged). Each winner then runs `$elfhunt claim` and picks one prize with a button. Ranking: most elves, then most boards cleared, then most Santas. The award and every pick are saved in the database (`christmas_elfhunt_prizes`), so nothing can be claimed twice, even after a restart.

  | Place | Snowflakes | Plus one of |
  |---|---|---|
  | 🥇 1st | 3,000 | 3 Divine, 3 Fortune or 6 Legendary crates |
  | 🥈 2nd | 2,000 | 2 Divine, 2 Fortune or 4 Legendary crates |
  | 🥉 3rd | 1,500 | 1 Divine, 1 Fortune or 3 Legendary crates |
  | 4th–10th | 500 | 1 Legendary, 1 Fortune or 4 Magic crates |

  The numbers are `PRIZE_TIERS` in `elfhunt/logic.py`.
- Safe to spam: one player's picks run one at a time, so a double press can't spend a pick twice. Each pick and its reward are saved in one transaction; if that fails, the pick isn't used. Players without a character can't pick. Alts have their own board (`$alt elfhunt`).

Simulated over 20 days with 18 picks a day: about **2,200 snowflakes** picking at random and about **4,000** using the hints. Santa turns up for about 1 player in 4. Because of the daily limit, players who check in a few times a day get as much as grinders.

## Commands

| Command | Who | What it does |
|---|---|---|
| `calendar` (`cal`, `advent`) | players | Your advent shelf: open today's present (and any you missed). Use `$alt cal` for your alt. |
| `krampus` | anyone | The tracker: health, phase, team standings, and your own team. |
| `krampus join` (`strike`, `hit`) | players | Join the finale while it's gathering, for players not on a team yet (team players are in automatically). Same as the Join button. Use `$alt krampus join` for your alt. |
| `krampus claim` | players | After the finale, players active on 15+ days pick a Legendary, Fortune or Divine crate. Once. |
| `elfhunt` (`elves`, `elf`) | players | Your Elf Hunt board. Use `$alt elfhunt` for your alt. |
| `elfhunt top` | anyone | Most elves found, and Santa finders. |
| `elfhunt claim` (`prize`) | players | Top 10, after the hunt: pick your prize. Once. Use `$alt elfhunt claim` for your alt. |
| `krampus top` (`lb`, `leaderboard`) | anyone | Leaderboard embed: team totals, top 10 damage dealers (season, or finale once it starts), your own rank, and the top 3 golden-present finders. Players are tagged but not pinged. |
| `cs`, `cs buy <number> [amount]` | players | The Christmas shop and coal exchange, and buying by number. The shop also has a buy menu. |
| `cs preview <number>` | players | Try a Christmas theme on your own card. Nothing is bought, granted or equipped. |
| `calendargift @player missed` (`calgift`) | GM | Give every open day the player hasn't claimed. Or name days: `calgift @p "6 7 9:2"` (`9:2` is the second option on a pick day). Paid like a normal claim, including the full-calendar bonus, but it doesn't hit Krampus. Future days can't be given. |
| `eventgift @player <reward> <amount> [why]` (`xmasgift`) | GM | Make up for a bug. Rewards: snowflakes, coal, shard, potion, krampus (a Krampus egg, one at a time), or a crate tier (common, uncommon, rare, magic, legendary, fortune, divine, mystery). Each has a per-gift maximum as a typo guard. |
| `eventgifts` | GM | The last 15 GM gifts since the bot started. Every gift is also in the bot log, and gifted calendar days are saved with `source = 'gm:<gm id>'`. |
| `krampus assign @a @b ...` | GM | Snake-draft the listed players into two teams. Most active first. |
| `krampus damage <amount> @player` | GM | Add damage, subject to the daily cap. |
| `krampus finale` | GM | Once Krampus is vulnerable: pings the Fablers role in the status channel, takes fighters for 15 minutes, then plays 20 rounds and pays out by itself. |
| `elfhunt open`, `elfhunt close` | GM | Open or close the Elf Hunt. Boards and totals are kept. |
| `elfhunt award` | GM | End the Elf Hunt for good: freeze the top 10 and let them pick prizes. Once. |
| `krampus status` | GM | Refresh the hourly status post now (it reposts if it was deleted). |
| `snowflakereset` | GM | Set every player's snowflakes to 0, after a confirm button. A backup table `christmas_snowflake_backup_<time>` is saved first. |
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
- **Golden presents:** a Fortune, Divine or Legendary crate, or a Krampus shard (which goes to Krampus).
- **Finale:** snowflakes, a Krampus egg for the winning team, and a crate of their choice for devoted players.
- **Activity:** snowflakes for every adventure, plus up to 300 a day from PvE, the tower and the ice dragon.

Snowflakes and crates are `profile` columns; potions go to `user_consumables` like the premium shop. Each payout and the progress it belongs to are written in one transaction, so a failure leaves nothing half done.

Tables are created by the cog on load (`store.py`):

- `christmas_calendar_claims`: one row per claimed day; day 0 is the full-calendar bonus. The primary key means a day can never be paid twice, even after a restart.
- `christmas_coal`: each player's coal. Each claim row also saves its surprise in `extra`.
- `christmas_devoted_claims`: the crate each devoted player picked (one row per player).
- `christmas_activity`: activity snowflakes earned per player per day, for the daily cap.
- `christmas_elfhunt`: each player's Elf Hunt board, picks and totals.
- `christmas_elfhunt_prizes`: each Elf Hunt winner's prize pick (one per player).
- `christmas_event_state`: Krampus (teams, damage, shards, phase, finale progress, the status and finale post ids). Saved every 30 seconds when something changed, at every finale step, and on unload. A restart during the finale carries on.

## The Krampus pet

**Krampus, The Yuletide Terror [Event]** is in `monsters.json` at level 10. It is not public, so it never turns up in the wild.

- Stats: 1,800 HP, 1,900 attack, 1,450 defense, Dark. That is 5,150 in all: the level 10 average (about 3,430) plus 50%, leaning toward attack. Like any egg, it also gets a rolled IV of up to 200 more points.
- Its picture is `assets/christmas/krampus/krampus_pet.png`, served from GitHub's raw URL on `main`. Until that file is pushed, the picture is blank.
- GMs can give one with `$eventgift @player krampus 1`.

## Going live

0. Before launch, if old Wintersday snowflakes should not carry over, run `$snowflakereset`. The shop has no stock to reset: crates are unlimited and each theme is once per player.
1. Deploy, then `$gitpull` and `$reload christmasevent` (or restart). It is already in `EXTRA_COGS` in `utils/boot_cogs.py`, so it loads at boot. The tables are created on load.
2. Don't load `cogs.wintersday` alongside it unless you want its other commands: this cog takes over `calendar` and the shop either way.
3. `$gmevent christmas on` so activities pay snowflakes.
4. Status channel (`STATUS_CHANNEL_ID` in `common.py`): give the bot Send Messages, Embed Links, Attach Files and Mention Everyone (to ping the Fablers role, unless the role is mentionable). For @everyone: View Channel, Read Message History and Add Reactions on; Send Messages, threads and slash commands off. The bot posts one status message and edits it every hour.
5. If the themes don't show in `$prpg themes`, `$reload profile`.
6. Around Dec 22–23, check `$krampus`. Once he is vulnerable, run `$krampus finale` (from any channel; it opens in the status channel).
7. For players who missed days through a bug or outage, use `$calendargift @player missed`.
