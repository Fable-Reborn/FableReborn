"""`$notes`: the rules in utils/notes.py, and the cog run against an in-memory stand-in for Postgres.

Covers the abuse checklist: notes stay with their owner, `$alt` notes are the alt's and its main may
press them, strangers can't press a notebook, old messages can't act on notes changed since, and
input (empty, too long, duplicates, a full notebook) is refused without writing anything.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import unittest
from types import SimpleNamespace

from cogs import notes as cog_module
from cogs.notes import NotebookView, NoteModal, Notes
from utils import boot_cogs
from utils import notes as lib


# ---- an in-memory stand-in for the player_notes table -----------------------------------------

class FakeConn:
    def __init__(self, db: "FakeDB"):
        self.db = db

    def transaction(self):
        return _Nothing()

    async def execute(self, query, *args):
        assert query == lib.LOCK_SQL, query

    async def fetch(self, query, *args):
        assert query.startswith("SELECT id, title, details FROM player_notes WHERE user_id = $1"), query
        rows = [r for r in self.db.rows if r["user_id"] == args[0]]
        return [dict(r) for r in sorted(rows, key=lambda r: (r["title"].lower(), r["id"]))]

    async def fetchval(self, query, *args):
        if query.startswith("SELECT count(*)"):
            return sum(1 for r in self.db.rows if r["user_id"] == args[0])
        if query.startswith("SELECT title FROM player_notes WHERE user_id = $1 AND lower(title) = lower($2)"):
            owner, title, note_id = args
            return next((r["title"] for r in self.db.rows if r["user_id"] == owner
                         and r["title"].lower() == title.lower() and r["id"] != note_id), None)
        if query.startswith("DELETE FROM player_notes WHERE id = $1 AND user_id = $2"):
            row = self.db.get(*args)
            if row is None:
                return None
            self.db.rows.remove(row)
            return row["title"]
        raise AssertionError(query)

    async def fetchrow(self, query, *args):
        if query.startswith("INSERT INTO player_notes"):
            owner, title, details = args
            self.db.next_id += 1
            row = {"id": self.db.next_id, "user_id": owner, "title": title, "details": details}
            self.db.rows.append(row)
            return dict(row)
        if query.startswith("SELECT details FROM player_notes WHERE id = $1 AND user_id = $2"):
            row = self.db.get(*args)
            return dict(row) if row else None
        if query.startswith("UPDATE player_notes SET"):
            note_id, owner, title, details = args
            row = self.db.get(note_id, owner)
            if row is None:
                return None
            row["title"] = title if title is not None else row["title"]
            row["details"] = details if details is not None else row["details"]
            return dict(row)
        raise AssertionError(query)


class _Nothing:
    def __init__(self, value=None):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class FakeDB(FakeConn):
    """Pool and connection in one."""

    def __init__(self):
        super().__init__(self)
        self.rows: list[dict] = []
        self.next_id = 100

    def acquire(self):
        return _Nothing(self)

    def get(self, note_id, owner):
        return next((r for r in self.rows if r["id"] == note_id and r["user_id"] == owner), None)


# ---- fake Discord bits -------------------------------------------------------------------------

class FakeResponse:
    def __init__(self):
        self.sent, self.edits, self.modals = [], [], []

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)

    async def send_modal(self, modal):
        self.modals.append(modal)


class FakeInteraction:
    def __init__(self, user_id, values=None):
        self.user = SimpleNamespace(id=user_id)
        self.response = FakeResponse()
        self.data = {"values": values} if values is not None else {}


class FakeCtx:
    def __init__(self, author_id, alt_invoker_id=None):
        self.author = SimpleNamespace(id=author_id)
        if alt_invoker_id is not None:
            self.alt_invoker_id = alt_invoker_id
        self.clean_prefix = "$"
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return SimpleNamespace(edit=None)

    @property
    def last(self):
        return self.sent[-1][0]

    @property
    def last_view(self):
        return self.sent[-1][1].get("view")


ALICE, BOB, ALT, MAIN = 1, 2, 30, 40


async def press(view, interaction, callback):
    """What discord.py does: the view's check first, then the button."""
    if await view.interaction_check(interaction):
        await callback(interaction)
        return True
    return False


# ---- the rules ---------------------------------------------------------------------------------

class TestRules(unittest.TestCase):
    def test_split_input(self):
        self.assertEqual(lib.split_input("  Raid   plan | hit the  boss\n\n\n\nthen heal | twice "),
                         ("Raid plan", "hit the  boss\n\nthen heal | twice"))
        self.assertEqual(lib.split_input("Just a title"), ("Just a title", ""))
        for text, code in (("", "empty"), ("   ", "empty"), (" | details", "empty_title"),
                           ("x" * (lib.MAX_TITLE + 1), "long_title"),
                           ("t | " + "x" * (lib.MAX_DETAILS + 1), "long_details")):
            with self.assertRaises(lib.NoteProblem) as caught:
                lib.split_input(text)
            self.assertEqual(caught.exception.code, code, text)
        with self.assertRaises(lib.NoteProblem):
            lib.split_input("no bar here", need_details=True)

    def test_titles_and_details(self):
        self.assertEqual(lib.clean_title("a\nb\tc"), "a b c")
        with self.assertRaises(lib.NoteProblem):
            lib.clean_title("a | b")
        with self.assertRaises(lib.NoteProblem):
            lib.clean_details("   \n ", allow_empty=False)
        self.assertEqual(lib.clean_details("line  \r\nnext"), "line\nnext")
        with self.assertRaises(lib.NoteProblem):
            lib.joined_details("x" * lib.MAX_DETAILS, "more")
        self.assertEqual(lib.joined_details("", "first"), "first")
        self.assertEqual(lib.joined_details("a", "b"), "a\nb")

    def test_room(self):
        lib.check_room(lib.MAX_NOTES - 1)
        with self.assertRaises(lib.NoteProblem):
            lib.check_room(lib.MAX_NOTES)

    def test_find_is_case_insensitive_and_title_beats_number(self):
        notes = [lib.Note(7, "Boss Plan", ""), lib.Note(8, "2026", ""), lib.Note(2026, "Other", "")]
        self.assertEqual(lib.find(notes, "  boss   PLAN ").id, 7)
        self.assertEqual(lib.find(notes, "#7").id, 7)
        self.assertEqual(lib.find(notes, "8").id, 8)
        self.assertEqual(lib.find(notes, "2026").id, 8)     # the title, not note #2026
        self.assertEqual(lib.find(notes, "#2026").id, 2026)  # a # means the number
        self.assertIsNone(lib.find(notes, "nope"))
        self.assertIsNone(lib.find(notes, "  "))
        self.assertIsNone(lib.find(notes, "99"))

    def test_search_needs_every_word_titles_first(self):
        notes = [lib.Note(1, "Pets", "feed the dragon"), lib.Note(2, "Dragon", "egg hatches friday"),
                 lib.Note(3, "Misc", "nothing")]
        self.assertEqual([n.id for n in lib.search(notes, "DRAGON")], [2, 1])
        self.assertEqual([n.id for n in lib.search(notes, "dragon feed")], [1])
        self.assertEqual(lib.search(notes, "   "), [])
        self.assertEqual(lib.search(notes, "%"), [])

    def test_display_helpers(self):
        self.assertEqual(lib.truncate("abcdef", 4), "abc…")
        self.assertEqual(lib.truncate("abc", 4), "abc")
        piece = lib.snippet("x " * 100 + "needle " + "y " * 100, "needle")
        self.assertIn("needle", piece)
        self.assertLessEqual(len(piece), lib.SNIPPET + 2)
        self.assertNotIn("@everyone", lib.safe("hi @everyone and @HERE"))
        self.assertEqual(lib.page(list(range(20)), 99, 8), ([16, 17, 18, 19], 2))
        self.assertEqual(lib.page([], 5, 8), ([], 0))
        self.assertEqual(lib.page_count(0), 1)
        line = lib.list_line(lib.Note(1, "t" * lib.MAX_TITLE, "d" * lib.MAX_DETAILS))
        self.assertLess(len(line), lib.MAX_TITLE + lib.PREVIEW + 40)

    def test_registered_and_table(self):
        self.assertIn("cogs.notes", boot_cogs.EXTRA_COGS)
        self.assertIn("player_notes_owner_title", lib.TABLE_SQL)
        self.assertIn("lower(title)", lib.TABLE_SQL)

    def test_every_query_is_scoped_to_the_owner(self):
        source = re.sub(r'"\s*\n\s*"', "", inspect.getsource(cog_module))  # join literals split over lines
        queries = re.findall(r'"((?:SELECT|INSERT|UPDATE|DELETE)[^"]*player_notes[^"]*)"', source)
        self.assertGreaterEqual(len(queries), 6)
        for query in queries:
            self.assertIn("user_id", query, query)


# ---- the cog -----------------------------------------------------------------------------------

class CogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = FakeDB()
        self.cog = Notes(SimpleNamespace(pool=self.db))

    async def run_cmd(self, name, ctx, **kwargs):
        command = getattr(self.cog, name)
        await command.callback(self.cog, ctx, **kwargs)

    async def test_add_view_and_duplicates(self):
        ctx = FakeCtx(ALICE)
        await self.run_cmd("add", ctx, text="Boss Plan | dodge left")
        self.assertIn("Saved", ctx.last)
        await self.run_cmd("add", ctx, text="boss plan | again")
        self.assertIn("already have", ctx.last)
        self.assertEqual(len(self.db.rows), 1)
        await self.run_cmd("add", ctx, text="  |  ")
        self.assertEqual(len(self.db.rows), 1)
        # Bob can have his own "Boss Plan" and can't see Alice's.
        bob = FakeCtx(BOB)
        await self.run_cmd("add", bob, text="BOSS PLAN | mine")
        self.assertEqual(len(self.db.rows), 2)
        await self.run_cmd("view", bob, title="#101")
        self.assertIn("no note", bob.last)
        await self.run_cmd("view", bob, title="boss plan")
        embed = bob.sent[-1][1]["embed"]
        self.assertEqual(embed.description, "mine")
        await self.run_cmd("notes", ctx, title="BOSS plan")        # `$notes <title>` opens it too
        self.assertEqual(ctx.sent[-1][1]["embed"].description, "dodge left")

    async def test_full_notebook_refuses(self):
        ctx = FakeCtx(ALICE)
        for i in range(lib.MAX_NOTES):
            await self.cog.create(ALICE, f"note {i}", "")
        await self.run_cmd("add", ctx, text="one more")
        self.assertIn("full", ctx.last)
        self.assertEqual(len(self.db.rows), lib.MAX_NOTES)
        await self.cog.create(BOB, "bob's", "")   # someone else's notebook is not full

    async def test_edit_append_rename_delete_stay_with_the_owner(self):
        alice = await self.cog.create(ALICE, "Alpha", "one")
        await self.cog.create(ALICE, "Beta", "")
        bob = await self.cog.create(BOB, "Bobs", "secret")
        for kwargs in ({"details": "hacked"}, {"title": "hacked"}, {"append": "hacked"}):
            with self.assertRaises(lib.NoteProblem):
                await self.cog.update(ALICE, bob.id, **kwargs)
        self.assertIsNone(await self.cog.delete(ALICE, bob.id))
        self.assertEqual(self.db.get(bob.id, BOB)["details"], "secret")

        ctx = FakeCtx(ALICE)
        await self.run_cmd("append", ctx, text="alpha | two")
        self.assertEqual(self.db.get(alice.id, ALICE)["details"], "one\ntwo")
        await self.run_cmd("append", ctx, text="alpha | " + "x" * lib.MAX_DETAILS)
        self.assertEqual(self.db.get(alice.id, ALICE)["details"], "one\ntwo")
        await self.run_cmd("edit", ctx, text="ALPHA | fresh")
        self.assertEqual(self.db.get(alice.id, ALICE)["details"], "fresh")
        await self.run_cmd("edit", ctx, text="alpha |   ")
        self.assertIn("Write something", ctx.last)
        await self.run_cmd("rename", ctx, text="alpha | beta")
        self.assertIn("already have", ctx.last)
        await self.run_cmd("rename", ctx, text="alpha | ALPHA")     # a case-only rename is fine
        self.assertEqual(self.db.get(alice.id, ALICE)["title"], "ALPHA")
        await self.run_cmd("rename", ctx, text="Bobs | mine now")
        self.assertIn("no note", ctx.last)
        await self.run_cmd("delete_note", ctx, title="alpha")
        view = ctx.last_view
        self.assertTrue(view.deleting)
        self.assertIsNotNone(self.db.get(alice.id, ALICE))          # nothing deleted before the confirm
        self.assertTrue(await press(view, FakeInteraction(ALICE), view.confirm_delete))
        self.assertIsNone(self.db.get(alice.id, ALICE))

    async def test_alt_notes_are_the_alts_and_the_main_may_press(self):
        ctx = FakeCtx(ALT, alt_invoker_id=MAIN)
        await self.run_cmd("add", ctx, text="Alt note | for the alt")
        self.assertEqual({r["user_id"] for r in self.db.rows}, {ALT})
        await self.run_cmd("notes", ctx, title=None)
        view = ctx.last_view
        self.assertEqual(view.owner_id, ALT)
        self.assertEqual(view.allowed, frozenset({ALT, MAIN}))
        main = FakeInteraction(MAIN)
        self.assertTrue(await press(view, main, view.new))
        modal = main.response.modals[0]
        modal.note_title._value, modal.details._value = "From main", "x"
        await modal.on_submit(FakeInteraction(MAIN))
        self.assertEqual({r["user_id"] for r in self.db.rows}, {ALT})   # saved for the alt, never the main
        self.assertEqual(len(self.db.rows), 2)

    async def test_strangers_cannot_press(self):
        await self.cog.create(ALICE, "Alpha", "one")
        ctx = FakeCtx(ALICE)
        await self.run_cmd("view", ctx, title="alpha")
        view = ctx.last_view
        stranger = FakeInteraction(BOB)
        for callback in (view.ask_delete, view.edit, view.private_copy, view.back):
            self.assertFalse(await press(view, stranger, callback))
        self.assertEqual(len(stranger.response.sent), 4)
        self.assertTrue(all(kwargs.get("ephemeral") for _, kwargs in stranger.response.sent))
        self.assertFalse(stranger.response.modals or stranger.response.edits)
        self.assertEqual(len(self.db.rows), 1)
        self.assertFalse(view.deleting)

    async def test_old_messages_see_the_current_notes(self):
        note = await self.cog.create(ALICE, "Alpha", "one")
        ctx = FakeCtx(ALICE)
        await self.run_cmd("delete_note", ctx, title="alpha")
        old = ctx.last_view
        await self.cog.delete(ALICE, note.id)                          # deleted from another message
        again = await self.cog.create(ALICE, "Alpha", "new one")       # same title, new note
        stale = FakeInteraction(ALICE)
        self.assertTrue(await press(old, stale, old.confirm_delete))
        self.assertIsNotNone(self.db.get(again.id, ALICE))             # the new note survives
        self.assertIn("already gone", stale.response.edits[0]["embed"].description)

        await self.run_cmd("view", ctx, title="alpha")
        view = ctx.last_view
        await self.cog.delete(ALICE, again.id)
        press_edit = FakeInteraction(ALICE)
        self.assertTrue(await press(view, press_edit, view.edit))
        self.assertFalse(press_edit.response.modals)                   # no form for a deleted note
        self.assertIsNone(view.open_id)

        # A form opened before the note was deleted saves nothing.
        third = await self.cog.create(ALICE, "Gamma", "g")
        await self.run_cmd("view", ctx, title="gamma")
        view = ctx.last_view
        opened = FakeInteraction(ALICE)
        await press(view, opened, view.edit)
        modal = opened.response.modals[0]
        await self.cog.delete(ALICE, third.id)
        submit = FakeInteraction(ALICE)
        modal.note_title._value, modal.details._value = "Gamma", "changed"
        await modal.on_submit(submit)
        self.assertIn("no longer exists", submit.response.sent[0][0])
        self.assertEqual([r for r in self.db.rows if r["user_id"] == ALICE], [])

    async def test_pages_fit_discord_limits(self):
        for i in range(lib.MAX_NOTES):
            await self.cog.create(ALICE, f"{i:02d}" + "t" * (lib.MAX_TITLE - 2), "d" * lib.MAX_DETAILS)
        ctx = FakeCtx(ALICE)
        await self.run_cmd("notes", ctx, title=None)
        view = ctx.last_view
        pages = lib.page_count(lib.MAX_NOTES)
        for number in range(pages):
            view.page = number
            view.build()
            embed = view.embed()
            self.assertLessEqual(len(embed.description), 4096)
            self.assertLessEqual(len(embed), 6000)
            menu = view.children[0]
            self.assertLessEqual(len(menu.options), 25)
            for option in menu.options:
                self.assertLessEqual(len(option.label), 100)
                self.assertLessEqual(len(option.description or ""), 100)
        self.assertTrue(view.children[1].disabled is False)            # previous page exists on the last page
        new_button = next(c for c in view.children if getattr(c, "label", None) == "New note")
        self.assertTrue(new_button.disabled)                           # notebook full

        await self.run_cmd("search", ctx, words="05")
        results = ctx.last_view
        self.assertEqual([n.title[:2] for n in results.shown], ["05"])
        self.assertLessEqual(len(results.embed().description), 4096)

    async def test_paging_and_picking(self):
        for i in range(lib.PAGE_SIZE + 2):
            await self.cog.create(ALICE, f"n{i:02d}", "")
        ctx = FakeCtx(ALICE)
        await self.run_cmd("notes", ctx, title=None)
        view = ctx.last_view
        await press(view, FakeInteraction(ALICE), view.next)
        self.assertEqual(view.page, 1)
        await press(view, FakeInteraction(ALICE), view.next)          # past the end: stays on the last page
        self.assertEqual(view.page, 1)
        bob_note = await self.cog.create(BOB, "bob", "secret")
        await press(view, FakeInteraction(ALICE, values=[str(bob_note.id)]), view.pick)
        self.assertIsNone(view.open_note)                              # someone else's id opens nothing
        mine = self.db.rows[0]["id"]
        await press(view, FakeInteraction(ALICE, values=[str(mine)]), view.pick)
        self.assertEqual(view.open_note.id, mine)

    async def test_form_limits_match_the_rules(self):
        view = NotebookView(self.cog, ALICE, frozenset({ALICE}), "$", [])
        modal = NoteModal(view, lib.Note(1, "T", "D"))
        self.assertEqual(modal.note_title.max_length, lib.MAX_TITLE)
        self.assertEqual(modal.details.max_length, lib.MAX_DETAILS)
        self.assertEqual((modal.note_title.default, modal.details.default), ("T", "D"))


# ---- `$notes create`: the step-by-step walkthrough ---------------------------------------------

class FakeBot:
    """bot.wait_for("message") over a queue of chat messages; messages the check refuses are skipped."""

    def __init__(self, pool, messages):
        self.pool, self.messages = pool, list(messages)

    async def wait_for(self, event, *, timeout, check):
        assert event == "message"
        while self.messages:
            message = self.messages.pop(0)
            if check(message):
                return message
        raise asyncio.TimeoutError


def chat(author_id, content, channel_id=5):
    return SimpleNamespace(author=SimpleNamespace(id=author_id), content=content,
                           channel=SimpleNamespace(id=channel_id))


class WalkthroughTests(unittest.IsolatedAsyncioTestCase):
    async def walk(self, messages, author=ALICE, alt_invoker_id=None, setup=None):
        self.db = FakeDB()
        self.cog = Notes(FakeBot(self.db, messages))
        if setup:
            await setup(self.cog)
        ctx = FakeCtx(author, alt_invoker_id)
        ctx.channel = SimpleNamespace(id=5)
        await self.cog.create_walkthrough.callback(self.cog, ctx, text=None)
        self.assertEqual(self.cog.walking, set())
        return ctx, [c for c, _ in ctx.sent]

    def saved(self, owner=ALICE):
        return [(r["title"], r["details"]) for r in self.db.rows if r["user_id"] == owner]

    async def test_asks_title_then_content(self):
        ctx, said = await self.walk([chat(ALICE, "  Raid   plan "), chat(ALICE, "hit left\nthen heal")])
        self.assertIn("title", said[0])
        self.assertIn("content of _Raid plan_", said[1])
        self.assertIn("Saved **Raid plan**", said[-1])
        self.assertEqual(self.saved(), [("Raid plan", "hit left\nthen heal")])

    async def test_ignores_other_people_channels_and_commands(self):
        await self.walk([chat(BOB, "Bob's title"), chat(ALICE, "wrong channel", channel_id=9),
                         chat(ALICE, "$profile"), chat(ALICE, "Mine"), chat(BOB, "bob text"), chat(ALICE, "my text")])
        self.assertEqual(self.saved(), [("Mine", "my text")])
        self.assertEqual(self.saved(BOB), [])

    async def test_cancel_and_timeout_save_nothing(self):
        _, said = await self.walk([chat(ALICE, "Title"), chat(ALICE, "CANCEL")])
        self.assertIn("Cancelled", said[-1])
        self.assertEqual(self.saved(), [])
        _, said = await self.walk([chat(ALICE, "Title")])
        self.assertIn("No answer", said[-1])
        self.assertEqual(self.saved(), [])

    async def test_text_only_and_retries(self):
        long_title = "x" * (lib.MAX_TITLE + 1)
        _, said = await self.walk([chat(ALICE, long_title), chat(ALICE, "Ok title"),
                                   chat(ALICE, ""), chat(ALICE, "real text")])
        self.assertTrue(any("at most" in line for line in said))
        self.assertTrue(any("Text only" in line for line in said))
        self.assertEqual(self.saved(), [("Ok title", "real text")])

    async def test_gives_up_after_three_refusals(self):
        _, said = await self.walk([chat(ALICE, "a | b")] * lib_tries() + [chat(ALICE, "late"), chat(ALICE, "text")])
        self.assertIn("Nothing was saved", said[-1])
        self.assertEqual(self.saved(), [])

    async def test_duplicate_title_asked_again(self):
        async def setup(cog):
            await cog.create(ALICE, "Boss Plan", "old")
        _, said = await self.walk([chat(ALICE, "boss PLAN"), chat(ALICE, "Boss Plan 2"), chat(ALICE, "new")],
                                  setup=setup)
        self.assertTrue(any("already have" in line for line in said))
        self.assertEqual(sorted(self.saved()), [("Boss Plan", "old"), ("Boss Plan 2", "new")])

    async def test_full_notebook_refused_before_asking(self):
        async def setup(cog):
            for i in range(lib.MAX_NOTES):
                await cog.create(ALICE, f"n{i}", "")
        _, said = await self.walk([chat(ALICE, "Extra"), chat(ALICE, "text")], setup=setup)
        self.assertEqual(len(said), 1)
        self.assertIn("full", said[0])

    async def test_alt_main_answers_for_the_alt(self):
        await self.walk([chat(BOB, "stranger"), chat(MAIN, "Alt plan"), chat(MAIN, "for the alt")],
                        author=ALT, alt_invoker_id=MAIN)
        self.assertEqual(self.saved(ALT), [("Alt plan", "for the alt")])
        self.assertEqual(self.saved(MAIN), [])

    async def test_one_walkthrough_at_a_time(self):
        self.db = FakeDB()
        cog = Notes(FakeBot(self.db, []))
        cog.walking.add(MAIN)
        ctx = FakeCtx(ALT, alt_invoker_id=MAIN)      # the main is mid-walkthrough: their alt can't start one
        ctx.channel = SimpleNamespace(id=5)
        await cog.create_walkthrough.callback(cog, ctx, text=None)
        self.assertIn("already writing", ctx.last)
        self.assertEqual(cog.walking, {MAIN})

    async def test_create_with_text_saves_in_one_go(self):
        self.db = FakeDB()
        cog = Notes(FakeBot(self.db, []))
        ctx = FakeCtx(ALICE)
        ctx.channel = SimpleNamespace(id=5)
        await cog.create_walkthrough.callback(cog, ctx, text="Quick | note")
        self.assertEqual(self.saved(), [("Quick", "note")])


def lib_tries():
    return cog_module.WALK_TRIES


if __name__ == "__main__":
    unittest.main()
