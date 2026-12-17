"""Player notes: `$notes`, a private notebook each player keeps in the bot.

`$notes` opens the notebook (pages of notes, a menu to open one, buttons to write, edit, rename and
delete). The subcommands do the same from the chat: `$notes add Title | details`, `$notes view`,
`$notes edit`, `$notes append`, `$notes rename`, `$notes delete` and `$notes search`.

Notes belong to the account the command runs as, so through `$alt` they are the alt's; the main who
typed `$alt` may press the alt's buttons, nobody else may. Every query is scoped to the owner's id,
and the notebook re-reads the notes on every press, so an old message never acts on a note that was
renamed or deleted since. Prefix commands can't reply privately, but button presses can: the
`Private copy` button sends the open page or note only the presser can see.
utils/notes.py has the rules.
"""
from __future__ import annotations

import asyncio

import discord
from discord.ext import commands

from utils import notes as lib
from utils.i18n import _, locale_doc

COLOUR = 0xC9A86A
VIEW_SECONDS = 600
WALK_SECONDS = 180   # how long `$notes create` waits for each answer
WALK_TRIES = 3       # answers it refuses before giving up
NO_PINGS = discord.AllowedMentions.none()


def acting_ids(ctx) -> frozenset:
    """Who may press a notebook opened by this command: its author, plus the main behind `$alt`."""
    allowed = {ctx.author.id}
    invoker = getattr(ctx, "alt_invoker_id", None)
    if invoker is not None:
        allowed.add(int(invoker))
    return frozenset(allowed)


# ---- the notebook ------------------------------------------------------------------------------

class NoteModal(discord.ui.Modal):
    """Write a new note, or edit one: title and details in one form."""

    def __init__(self, view: "NotebookView", note: lib.Note | None = None):
        super().__init__(title="Edit note" if note else "New note", timeout=VIEW_SECONDS)
        self.view, self.note_id = view, note.id if note else None
        self.note_title = discord.ui.TextInput(
            label="Title", max_length=lib.MAX_TITLE, default=note.title if note else None)
        self.details = discord.ui.TextInput(
            label="Details", style=discord.TextStyle.paragraph, required=False,
            max_length=lib.MAX_DETAILS, default=(note.details or None) if note else None)
        self.add_item(self.note_title)
        self.add_item(self.details)

    async def on_submit(self, interaction: discord.Interaction):
        await self.view.save(interaction, self.note_id, self.note_title.value, self.details.value)


class NotebookView(discord.ui.View):
    """One player's notebook: the list (or search results), one open note, or a delete to confirm.

    Acts only for `owner_id` and refuses every presser not in `allowed`. The notes are read again
    on every press, so the view never works from a stale copy."""

    def __init__(self, cog: "Notes", owner_id: int, allowed: frozenset, prefix: str, notes: list[lib.Note],
                 *, query: str | None = None, open_id: int | None = None, deleting: bool = False):
        super().__init__(timeout=VIEW_SECONDS)
        self.cog, self.owner_id, self.allowed, self.prefix = cog, owner_id, allowed, prefix
        self.notes, self.query, self.open_id, self.deleting = notes, query, open_id, deleting
        self.page = 0
        self.notice: str | None = None
        self.message: discord.Message | None = None
        self.build()

    # ---- what is shown ---------------------------------------------------------------------------

    @property
    def shown(self) -> list[lib.Note]:
        return lib.search(self.notes, self.query) if self.query else self.notes

    @property
    def open_note(self) -> lib.Note | None:
        return next((n for n in self.notes if n.id == self.open_id), None) if self.open_id is not None else None

    def embed(self) -> discord.Embed:
        note = self.open_note
        if note is not None:
            embed = discord.Embed(title=lib.truncate(note.title, 256), colour=COLOUR,
                                  description=lib.safe(note.details) if note.details else "*No details yet.*")
            if self.deleting:
                embed.add_field(name="Delete this note?", value="It can't be brought back.", inline=False)
            embed.set_footer(text=f"Note #{note.id} · {len(self.notes)}/{lib.MAX_NOTES} notes")
        else:
            items, self.page = lib.page(self.shown, self.page)
            if self.query:
                title = f"\U0001F50E Notes matching “{lib.truncate(lib.one_line(self.query), 60)}”"
                lines = [lib.list_line(n, lib.snippet(n.details, self.query)) for n in items]
                empty = "No note matches that. Try fewer or shorter words."
            else:
                title = "\U0001F4D2 Your notes"
                lines = [lib.list_line(n) for n in items]
                empty = (f"Your notebook is empty. Press **New note**, or type "
                         f"`{self.prefix}notes add Title | details`.")
            embed = discord.Embed(title=title, colour=COLOUR, description="\n".join(lines) or empty)
            embed.set_footer(text=(f"Page {self.page + 1}/{lib.page_count(len(self.shown))} · "
                                   f"{len(self.notes)}/{lib.MAX_NOTES} notes · pick one below to open it"))
        if self.notice:
            embed.description = f"{self.notice}\n\n{embed.description}"
            self.notice = None
        return embed

    def build(self):
        self.clear_items()
        note = self.open_note
        if self.open_id is not None and note is None:   # deleted or gone since: back to the list
            self.open_id, self.deleting = None, False
        if note is not None and self.deleting:
            self.button("Delete", discord.ButtonStyle.danger, self.confirm_delete, emoji="\U0001F5D1")
            self.button("Keep it", discord.ButtonStyle.secondary, self.cancel_delete)
        elif note is not None:
            self.button("Edit", discord.ButtonStyle.primary, self.edit, emoji="✏️")
            self.button("Delete", discord.ButtonStyle.danger, self.ask_delete)
            self.button("Back", discord.ButtonStyle.secondary, self.back)
            self.button("Private copy", discord.ButtonStyle.secondary, self.private_copy, emoji="\U0001F512")
        else:
            items, self.page = lib.page(self.shown, self.page)
            if items:
                menu = discord.ui.Select(placeholder="Open a note", row=0, options=[
                    discord.SelectOption(label=lib.truncate(lib.one_line(n.title), 100), value=str(n.id),
                                         description=lib.truncate(lib.one_line(n.details), 100) or None)
                    for n in items])
                menu.callback = self.pick
                self.add_item(menu)
            pages = lib.page_count(len(self.shown))
            self.button("◀", discord.ButtonStyle.secondary, self.prev, disabled=self.page == 0, row=1)
            self.button("▶", discord.ButtonStyle.secondary, self.next, disabled=self.page >= pages - 1, row=1)
            self.button("New note", discord.ButtonStyle.success, self.new, row=1,
                        disabled=len(self.notes) >= lib.MAX_NOTES, emoji="➕")
            if self.query:
                self.button("All notes", discord.ButtonStyle.secondary, self.clear_search, row=1)
            self.button("Private copy", discord.ButtonStyle.secondary, self.private_copy, row=1, emoji="\U0001F512")

    def button(self, label, style, callback, **kwargs):
        item = discord.ui.Button(label=label, style=style, **kwargs)
        item.callback = callback
        self.add_item(item)

    # ---- who may press ---------------------------------------------------------------------------

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.allowed:
            return True
        await interaction.response.send_message(
            f"These notes aren't yours. Open your own with `{self.prefix}notes`.", ephemeral=True)
        return False

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def redraw(self, interaction: discord.Interaction, *, reload: bool = True):
        if reload:
            self.notes = await self.cog.fetch(self.owner_id)
        self.build()
        await interaction.response.edit_message(embed=self.embed(), view=self, allowed_mentions=NO_PINGS)

    # ---- buttons ---------------------------------------------------------------------------------

    async def prev(self, interaction):
        self.page -= 1
        await self.redraw(interaction)

    async def next(self, interaction):
        self.page += 1
        await self.redraw(interaction)

    async def pick(self, interaction):
        values = (interaction.data or {}).get("values") or []
        self.open_id = int(values[0]) if values and str(values[0]).isdigit() else None
        self.deleting = False
        self.notes = await self.cog.fetch(self.owner_id)
        if self.open_note is None:
            self.notice = "That note was deleted."
        await self.redraw(interaction, reload=False)

    async def back(self, interaction):
        self.open_id, self.deleting = None, False
        await self.redraw(interaction)

    async def clear_search(self, interaction):
        self.query, self.page = None, 0
        await self.redraw(interaction)

    async def new(self, interaction):
        await interaction.response.send_modal(NoteModal(self))

    async def edit(self, interaction):
        self.notes = await self.cog.fetch(self.owner_id)
        note = self.open_note
        if note is None:
            self.notice = "That note was deleted."
            return await self.redraw(interaction, reload=False)
        await interaction.response.send_modal(NoteModal(self, note))

    async def ask_delete(self, interaction):
        self.deleting = True
        await self.redraw(interaction)

    async def cancel_delete(self, interaction):
        self.deleting = False
        await self.redraw(interaction)

    async def confirm_delete(self, interaction):
        note_id, self.deleting = self.open_id, False
        title = await self.cog.delete(self.owner_id, note_id) if note_id is not None else None
        self.open_id = None
        self.notice = (f"\U0001F5D1 Deleted **{lib.safe(lib.truncate(title, lib.MAX_TITLE))}**." if title
                       else "That note was already gone.")
        await self.redraw(interaction)

    async def private_copy(self, interaction):
        """The page or note as it is now, sent so only the presser sees it."""
        self.notes = await self.cog.fetch(self.owner_id)
        self.build()
        await interaction.response.send_message(embed=self.embed(), ephemeral=True, allowed_mentions=NO_PINGS)

    async def save(self, interaction: discord.Interaction, note_id: int | None, title: str, details: str):
        """A submitted form: a new note (note_id None) or new title and details for one."""
        try:
            if note_id is None:
                note = await self.cog.create(self.owner_id, title, details)
                self.notice = f"✅ Saved **{lib.safe(note.title)}**."
            else:
                note = await self.cog.update(self.owner_id, note_id, title=title, details=details)
                self.notice = "✅ Saved."
        except lib.NoteProblem as problem:
            return await interaction.response.send_message(problem.message, ephemeral=True)
        self.open_id, self.deleting, self.query = note.id, False, None
        await self.redraw(interaction)


# ---- the cog -----------------------------------------------------------------------------------

class Notes(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.walking: set[int] = set()   # accounts answering a `$notes create` walkthrough right now

    async def cog_load(self):
        async with self.bot.pool.acquire() as conn:
            await conn.execute(lib.TABLE_SQL)

    # ---- the database (every query is scoped to the owner) ---------------------------------------

    async def fetch(self, owner_id: int) -> list[lib.Note]:
        rows = await self.bot.pool.fetch(
            "SELECT id, title, details FROM player_notes WHERE user_id = $1 ORDER BY lower(title), id", owner_id)
        return [lib.Note.from_row(row) for row in rows]

    async def create(self, owner_id: int, title: str, details: str) -> lib.Note:
        title, details = lib.clean_title(title), lib.clean_details(details)
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(lib.LOCK_SQL, str(owner_id))
                lib.check_room(await conn.fetchval("SELECT count(*) FROM player_notes WHERE user_id = $1", owner_id))
                await self._check_free(conn, owner_id, title, None)
                row = await conn.fetchrow(
                    "INSERT INTO player_notes (user_id, title, details) VALUES ($1, $2, $3) RETURNING id, title, details",
                    owner_id, title, details)
        return lib.Note.from_row(row)

    async def update(self, owner_id: int, note_id: int, *, title: str | None = None, details: str | None = None,
                     append: str | None = None) -> lib.Note:
        """New title and/or details for one of the owner's notes; `append` adds a line to the details."""
        title = lib.clean_title(title) if title is not None else None
        details = lib.clean_details(details) if details is not None else None
        extra = lib.clean_details(append, allow_empty=False) if append is not None else None
        async with self.bot.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(lib.LOCK_SQL, str(owner_id))
                current = await conn.fetchrow(
                    "SELECT details FROM player_notes WHERE id = $1 AND user_id = $2", note_id, owner_id)
                if current is None:
                    raise lib.NoteProblem("gone", "That note no longer exists.")
                if title is not None:
                    await self._check_free(conn, owner_id, title, note_id)
                if extra is not None:
                    details = lib.joined_details(current["details"] or "", extra)
                row = await conn.fetchrow(
                    "UPDATE player_notes SET title = COALESCE($3, title), details = COALESCE($4, details), "
                    "updated_at = now() WHERE id = $1 AND user_id = $2 RETURNING id, title, details",
                    note_id, owner_id, title, details)
        return lib.Note.from_row(row)

    async def delete(self, owner_id: int, note_id: int) -> str | None:
        return await self.bot.pool.fetchval(
            "DELETE FROM player_notes WHERE id = $1 AND user_id = $2 RETURNING title", note_id, owner_id)

    @staticmethod
    async def _check_free(conn, owner_id: int, title: str, note_id: int | None):
        clash = await conn.fetchval(
            "SELECT title FROM player_notes WHERE user_id = $1 AND lower(title) = lower($2) AND id IS DISTINCT FROM $3",
            owner_id, title, note_id)
        if clash is not None:
            raise lib.NoteProblem("duplicate", f"You already have a note called **{lib.safe(clash)}**.")

    # ---- helpers ---------------------------------------------------------------------------------

    async def send_notebook(self, ctx, *, query=None, open_id=None, deleting=False, notice=None, notes=None):
        notes = notes if notes is not None else await self.fetch(ctx.author.id)
        view = NotebookView(self, ctx.author.id, acting_ids(ctx), ctx.clean_prefix, notes,
                            query=query, open_id=open_id, deleting=deleting)
        view.notice = notice
        view.message = await ctx.send(embed=view.embed(), view=view, allowed_mentions=NO_PINGS)
        return view

    async def say(self, ctx, text: str):
        await ctx.send(text, allowed_mentions=NO_PINGS)

    async def resolve(self, ctx, query: str):
        """(the note `query` names or None, all the owner's notes); says so when there's no such note."""
        notes = await self.fetch(ctx.author.id)
        note = lib.find(notes, query)
        if note is None:
            if not lib.one_line(query):
                await self.say(ctx, "Which note? Give its title or its number.")
            else:
                await self.say(ctx, f"You have no note called **{lib.safe(lib.truncate(lib.one_line(query), lib.MAX_TITLE))}**. "
                                    f"Find it with `{ctx.clean_prefix}notes search <words>`.")
        return note, notes

    # ---- commands --------------------------------------------------------------------------------

    @commands.group(invoke_without_command=True, aliases=["note", "notebook"], brief=_("Your private notebook"))
    @locale_doc
    async def notes(self, ctx, *, title: str = None):
        _(
            """`[title]` - a note to open, by title or number; leave out to list them all

            Your own notebook: up to 50 notes, each with a title and details. Only you can open or press your notebook. Through `{prefix}alt` the notes are your alt's.

            `{prefix}notes create` - write a note step by step
            `{prefix}notes add Title | details` - write a note in one go
            `{prefix}notes view <title>` - read one
            `{prefix}notes edit <title> | new details` - replace the details
            `{prefix}notes append <title> | more` - add a line to the details
            `{prefix}notes rename <title> | new title` - rename one
            `{prefix}notes delete <title>` - delete one
            `{prefix}notes search <words>` - find notes by title or details

            Messages in a channel can be seen by others: press **Private copy** to see a page only you can read."""
        )
        if title:
            return await self.open_note(ctx, title)
        await self.send_notebook(ctx)

    @notes.command(name="add", aliases=["write"], brief=_("Write a note in one go"))
    @locale_doc
    async def add(self, ctx, *, text: str = None):
        _(
            """`<title> | [details]` - the title, a `|`, then the details

            Writes a new note. Titles are unique (case ignored), up to 80 characters; details up to 1500. Leave the text out to get a form instead."""
        )
        if not text:
            return await self.send_notebook(
                ctx, notice=f"Press **New note** to write one, or type `{ctx.clean_prefix}notes add Title | details`.")
        try:
            title, details = lib.split_input(text)
            note = await self.create(ctx.author.id, title, details)
        except lib.NoteProblem as problem:
            return await self.say(ctx, problem.message)
        await self.say(ctx, f"✅ Saved **{lib.safe(note.title)}** (note `#{note.id}`).")

    @notes.command(name="create", aliases=["new"], brief=_("Write a note step by step"))
    @locale_doc
    async def create_walkthrough(self, ctx, *, text: str = None):
        _(
            """Writes a new note step by step: the bot asks for the title, then for the note's text. Type `cancel` at any step to stop.

            `{prefix}notes create Title | details` saves it in one go instead."""
        )
        if text:
            return await self.add.callback(self, ctx, text=text)
        typers = acting_ids(ctx)
        if typers & self.walking:
            return await self.say(ctx, "You're already writing a note: answer that one first, or type `cancel`.")
        owner = ctx.author.id
        try:
            lib.check_room(len(await self.fetch(owner)))
        except lib.NoteProblem as problem:
            return await self.say(ctx, problem.message)
        self.walking |= typers
        try:
            async def check_title(text):
                title = lib.clean_title(text)
                clash = next((n for n in await self.fetch(owner) if n.title.lower() == title.lower()), None)
                if clash is not None:
                    raise lib.NoteProblem("duplicate", f"You already have a note called **{lib.safe(clash.title)}**.")
                return title

            title = await self.ask(ctx, typers, "📝 **What's this note's title?** "
                                   f"(up to {lib.MAX_TITLE} characters, or `cancel`)", check_title)
            if title is None:
                return
            details = await self.ask(
                ctx, typers, f"📝 **What's the content of _{lib.safe(title)}_?** Text only, up to "
                f"{lib.MAX_DETAILS} characters (or `cancel`).",
                lambda text: lib.clean_details(text, allow_empty=False))
            if details is None:
                return
            try:
                note = await self.create(owner, title, details)
            except lib.NoteProblem as problem:
                return await self.say(ctx, f"{problem.message} Nothing was saved.")
        finally:
            self.walking -= typers
        await self.say(ctx, f"✅ Saved **{lib.safe(note.title)}** (note `#{note.id}`). "
                            f"Open it with `{ctx.clean_prefix}notes {lib.safe(note.title)}`.")

    async def ask(self, ctx, typers: frozenset, prompt: str, clean):
        """Ask, then take the next text message from the player in this channel, cleaned by `clean`
        (a function, sync or async, that raises NoteProblem to refuse it). None if they cancel, go quiet
        or are refused WALK_TRIES times. Messages that start with the prefix are commands, not answers."""
        channel_id = ctx.channel.id
        await self.say(ctx, prompt)

        def is_answer(message):
            return (message.author.id in typers and message.channel.id == channel_id
                    and not message.content.lstrip().startswith(ctx.clean_prefix))

        problem = ""
        for attempt in range(WALK_TRIES):
            try:
                message = await self.bot.wait_for("message", timeout=WALK_SECONDS, check=is_answer)
            except asyncio.TimeoutError:
                await self.say(ctx, f"⌛ No answer, so nothing was saved. Start again with `{ctx.clean_prefix}notes create`.")
                return None
            text = message.content.strip()
            if text.lower() == "cancel":
                await self.say(ctx, "Cancelled: nothing was saved.")
                return None
            if not text:
                problem = "Text only, please: pictures, files and stickers can't go in a note."
            else:
                try:
                    value = clean(text)
                    return await value if asyncio.iscoroutine(value) else value
                except lib.NoteProblem as refused:
                    problem = refused.message
            if attempt < WALK_TRIES - 1:
                await self.say(ctx, f"{problem} Try again, or type `cancel`.")
        await self.say(ctx, f"{problem} Nothing was saved. Start again with `{ctx.clean_prefix}notes create`.")
        return None

    @notes.command(name="view", aliases=["show", "open", "read"], brief=_("Read one of your notes"))
    @locale_doc
    async def view(self, ctx, *, title: str = ""):
        _("""`<title>` - the note's title or number

            Opens one of your notes.""")
        await self.open_note(ctx, title)

    async def open_note(self, ctx, title: str):
        note, notes = await self.resolve(ctx, title)
        if note is not None:
            await self.send_notebook(ctx, open_id=note.id, notes=notes)

    @notes.command(name="edit", brief=_("Replace a note's details"))
    @locale_doc
    async def edit(self, ctx, *, text: str = ""):
        _("""`<title> | <new details>` - the note, a `|`, then its new details

            Replaces the details of a note. Leave out the `|` part to open the note and edit it in a form.""")
        target, bar, details = text.partition("|")
        note, notes = await self.resolve(ctx, target)
        if note is None:
            return
        if not bar:
            return await self.send_notebook(ctx, open_id=note.id, notes=notes, notice="Press **Edit** to change this note.")
        try:
            lib.clean_details(details, allow_empty=False)
            note = await self.update(ctx.author.id, note.id, details=details)
        except lib.NoteProblem as problem:
            return await self.say(ctx, problem.message)
        await self.say(ctx, f"✏️ Updated **{lib.safe(note.title)}**.")

    @notes.command(name="append", aliases=["addto", "add-to"], brief=_("Add a line to a note"))
    @locale_doc
    async def append(self, ctx, *, text: str = ""):
        _("""`<title> | <text>` - the note, a `|`, then the line to add

            Adds a line to the end of a note's details.""")
        target, bar, extra = text.partition("|")
        if not bar:
            return await self.say(ctx, f"Write `{ctx.clean_prefix}notes append Title | text to add`.")
        note, _notes = await self.resolve(ctx, target)
        if note is None:
            return
        try:
            note = await self.update(ctx.author.id, note.id, append=extra)
        except lib.NoteProblem as problem:
            return await self.say(ctx, problem.message)
        await self.say(ctx, f"➕ Added to **{lib.safe(note.title)}**.")

    @notes.command(name="rename", brief=_("Rename a note"))
    @locale_doc
    async def rename(self, ctx, *, text: str = ""):
        _("""`<title> | <new title>` - the note, a `|`, then its new title

            Gives a note a new title.""")
        target, bar, new_title = text.partition("|")
        if not bar:
            return await self.say(ctx, f"Write `{ctx.clean_prefix}notes rename Old title | New title`.")
        note, _notes = await self.resolve(ctx, target)
        if note is None:
            return
        try:
            renamed = await self.update(ctx.author.id, note.id, title=new_title)
        except lib.NoteProblem as problem:
            return await self.say(ctx, problem.message)
        await self.say(ctx, f"\U0001F3F7️ Renamed **{lib.safe(note.title)}** to **{lib.safe(renamed.title)}**.")

    @notes.command(name="delete", aliases=["remove", "del", "rm"], brief=_("Delete a note"))
    @locale_doc
    async def delete_note(self, ctx, *, title: str = ""):
        _("""`<title>` - the note's title or number

            Deletes one of your notes, after you confirm.""")
        note, notes = await self.resolve(ctx, title)
        if note is not None:
            await self.send_notebook(ctx, open_id=note.id, deleting=True, notes=notes)

    @notes.command(name="search", aliases=["find"], brief=_("Search your notes"))
    @locale_doc
    async def search(self, ctx, *, words: str = ""):
        _("""`<words>` - what to look for

            Lists your notes whose title or details contain all of the words (case ignored).""")
        if not lib.one_line(words):
            return await self.say(ctx, f"Search for what? `{ctx.clean_prefix}notes search <words>`")
        await self.send_notebook(ctx, query=lib.truncate(lib.one_line(words), 100))


async def setup(bot):
    await bot.add_cog(Notes(bot))
