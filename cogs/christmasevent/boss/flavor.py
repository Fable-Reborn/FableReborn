"""Words for the Krampus finale: a story line each round, his taunts, hit names and the finish.

Text only, no game rules: nothing here changes damage or who wins. Lines are picked with the fight's
own random generator, and `pick` avoids repeating the last few lines it used.
"""

SNOW, GINGER = "Snow Elves", "Gingerbread Guard"

# Story lines for the team that did more damage this round. {who} is a fighter from that team.
TEAM_LINES = {
    SNOW: (
        "❄️ The Snow Elves skate circles around him, jabbing with icicles!",
        "❄️ A volley of snowballs packed with frost magic bursts across his horns!",
        "❄️ {who} slides between his hooves and strikes from behind!",
        "❄️ The Snow Elves summon a whiteout. Krampus swings blind at the swirling snow!",
        "❄️ Silver sleigh bells jingle as the Snow Elves charge in a wedge!",
        "❄️ {who} rides a sled down his back and lands a frozen blow!",
        "❄️ Frost creeps up his fur as the Snow Elves chant an old winter song!",
    ),
    GINGER: (
        "🍪 The Gingerbread Guard pelts him with frosted cannonballs!",
        "🍪 A wall of gingerbread shields pushes him back through the snow!",
        "🍪 {who} swings a candy-cane lance straight into his ribs!",
        "🍪 Gumdrop catapults fire from the ramparts. Sticky hits everywhere!",
        "🍪 The Gingerbread Guard locks icing-mortared shields and holds the line!",
        "🍪 {who} charges in, crumbs flying, and lands a crunching blow!",
        "🍪 Peppermint smoke bombs burst around him and the Guard strike from the haze!",
    ),
}
# Krampus's turn, mixed in now and then so he feels like he's fighting back.
KRAMPUS_LINES = (
    "👹 Krampus rattles his chains and every lantern in the square flickers...",
    "👹 He sweeps his birch switch and a whole row of fighters goes tumbling into the snow!",
    "👹 Krampus roars. Somewhere, a gingerbread house loses its roof.",
    "👹 His bells clang a crooked tune and the snow turns grey with soot.",
    "👹 He licks his teeth and counts the naughty ones out loud...",
    "👹 Krampus stamps a hoof and the frozen pond cracks under everyone's feet!",
)
LEAD_CHANGE = (
    "🔄 **The lead changes hands!** {team} pull ahead!",
    "🔄 **{team} take the lead!** The crowd goes wild!",
    "🔄 **A swing!** {team} are in front now!",
)

EVENTS = {
    "bell": ("🔔 **Bell Toll!**", "The church bells ring out over the square. Everyone strikes 25% harder this round!"),
    "blizzard": ("🌨️ **Blizzard!**", "A howling blizzard blows in. Everyone strikes 25% weaker this round."),
    "sack": ("🎒 **Sack Grab!**", "Krampus opens his sack wide. Twice as many fighters get stuffed inside!"),
    "naughty": ("📜 **Naughty List!**", "He unrolls a long scroll and reads out the top hitter of each team. In the sack you go!"),
    "miracle": ("✨ **Christmas Miracle!**", "The sack bursts at the seams. Everyone inside breaks free and fights this round!"),
}

TAUNTS = {
    75: (
        "👹 *\"You call that naughty? I've eaten worse for breakfast.\"*",
        "👹 *\"Ho, ho... no. My turn to laugh.\"*",
    ),
    50: (
        "👹 *\"My sack has room for ALL of you.\"*",
        "👹 *\"Half of me is still more than enough for you lot.\"*",
    ),
    25: (
        "👹 *\"No... no! Not the cookies! Keep them AWAY from me!\"*",
        "👹 *\"I'll be back next year... and the year after...\"*",
    ),
    10: (
        "👹 *\"The bells... STOP RINGING THE BELLS!\"*",
        "👹 *\"This isn't over! Nothing is ever over with Krampus!\"*",
    ),
}

FINAL_BLOW = (
    "🔔🔔🔔 **THE BELLS RING OUT!** <@{who}> lands the final blow and Krampus crashes into the snow!",
    "🔔🔔🔔 **HE FALLS!** <@{who}> strikes the last blow. His chains go quiet and the snow starts to fall softly.",
    "🔔🔔🔔 **IT'S OVER!** <@{who}> knocks Krampus flat. Somewhere, every child in town cheers in their sleep.",
)
ESCAPE = (
    "💨 A cloud of soot... and he's gone, laughing into the blizzard. *\"Until next Christmas!\"*",
    "💨 Krampus shrugs off his chains and vanishes up a chimney, cackling all the way.",
)


def pick(rng, lines: tuple, recent: list, keep: int = 4) -> str:
    """A line from `lines` not among the last `keep` used, when there's a choice. Notes it in `recent`."""
    fresh = [line for line in lines if line not in recent[-keep:]] or list(lines)
    line = rng.choice(fresh)
    recent.append(line)
    del recent[:-20]
    return line


def hit_name(crit: bool, shard: bool) -> str:
    """The name for the round's top hit. Words only: the damage is already decided."""
    if crit:
        return "🍭 Candy Cane Crit"
    if shard:
        return "💎 Shard-Forged Strike"
    return "🎁 Gift-Wrapped Haymaker"
