"""Christmas event: the present shelf, the advent calendar, and the Krampus boss.

Loaded as one cog package. Play is limited to the test channel and the tester roles in common.py.
"""

import logging

from .boss import ChristmasBoss
from .calendar import ChristmasCalendar
from .presents import ChristmasPresents

log = logging.getLogger(__name__)

# Top-level commands this cog owns. The old Wintersday cog also has a `calendar` command; if it is
# loaded, its command is taken over so this cog can load. Wintersday's other commands keep working.
TAKEOVER = ("calendar",)


async def setup(bot):
    for name in TAKEOVER:
        existing = bot.get_command(name)
        if existing is not None and existing.cog_name not in ("ChristmasCalendar",):
            bot.remove_command(name)
            log.warning("christmasevent: took over the `%s` command from %s", name, existing.cog_name)
    await bot.add_cog(ChristmasPresents(bot))
    await bot.add_cog(ChristmasCalendar(bot))
    await bot.add_cog(ChristmasBoss(bot))
