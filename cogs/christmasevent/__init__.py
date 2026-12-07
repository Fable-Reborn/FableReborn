"""Christmas event: the advent shelf (one present a day), the Krampus boss, and the Christmas shop.

Loaded as one cog package. Who can play, and where, is set in common.py (everyone, every channel).
"""

import logging

from .activity import ChristmasActivity
from .boss import ChristmasBoss
from .calendar import ChristmasCalendar
from .elfhunt import ChristmasElfHunt
from .gm import ChristmasGM
from .shop import ChristmasShop

log = logging.getLogger(__name__)

OUR_COGS = ("ChristmasCalendar", "ChristmasBoss", "ChristmasShop", "ChristmasGM", "ChristmasActivity", "ChristmasElfHunt")
# Commands the old Wintersday cog also has. If it is loaded, they are taken over so this cog can load:
# `calendar`, and the `xmasshop` shop with its `cs` alias. Wintersday's other commands keep working.
TAKEOVER = ("calendar", "xmasshop", "cs", "christmasshop")


async def setup(bot):
    for name in TAKEOVER:
        existing = bot.get_command(name)
        if existing is not None and existing.cog_name not in OUR_COGS:
            # Removing by the command's own name also drops its aliases.
            bot.remove_command(existing.name)
            log.warning("christmasevent: took over the `%s` command from %s", existing.name, existing.cog_name)
    await bot.add_cog(ChristmasCalendar(bot))
    await bot.add_cog(ChristmasBoss(bot))
    await bot.add_cog(ChristmasShop(bot))
    await bot.add_cog(ChristmasGM(bot))
    await bot.add_cog(ChristmasActivity(bot))
    await bot.add_cog(ChristmasElfHunt(bot))
