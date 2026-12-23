"""Buttons, missed scorecards and failed saves survive a restart."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ui.view import ViewStore

import cogs.recovery as rec
import cogs.submissions as subs
import config
from tests.integration.conftest import run


class Resp:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return bool(self.sent)

    async def send_message(self, text=None, **k):
        self.sent.append(k.get("content") or text)

    async def defer(self, **k):
        self.sent.append("defer")


def click(cid, message, user=7, kind=discord.InteractionType.component):
    return NS(type=kind, data={"custom_id": cid, "component_type": 2}, message=message,
              user=NS(id=user), channel_id=config.SUBMISSIONS_CHANNEL_ID, response=Resp(),
              followup=NS(send=AsyncMock()))


def post(label=None, cid="random", ephemeral=False, age=timedelta(0)):
    original = NS(id=50, author=NS(id=7), guild=NS(id=1), channel=NS(id=2), attachments=[], content="")
    chan = NS(id=2, fetch_message=AsyncMock(return_value=original), get_partial_message=lambda i: original)
    return NS(id=60, guild=NS(id=1), channel=chan, reference=NS(message_id=50, resolved=None),
              flags=NS(ephemeral=ephemeral), created_at=discord.utils.utcnow() - age,
              components=[NS(children=[NS(custom_id=cid, label=label)])], delete=AsyncMock())


ROW = ["2026-12-22 10:00:00", "P7", "7", "Messer", "Raider", "Falmire", "Agatha", "120", "60", "5", "No",
       "None", "link"] + [""] * 10 + ["33", "9000", "", "", ""]


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(rec._db, "get_submission_by_link", AsyncMock(return_value=None))
    monkeypatch.setattr(rec._db, "get_full_submission_by_link", AsyncMock(return_value=list(ROW)))
    return rec._db


def test_restarted_bot_answers_old_buttons(db):
    """Through discord.py's own dispatcher: a store that only knows the persistent view."""
    async def go():
        store = ViewStore(NS())
        store.add_view(rec.RunButtons())
        for cid, want in (("run:submit", "Which class"), ("run:edit", "Which field")):
            i = click(cid, post())
            store.dispatch_view(2, cid, i)
            await asyncio.sleep(0.05)
            assert want in i.response.sent[0]
    run(go())


def test_live_view_wins_over_the_fallback(db):
    async def go():
        store, hits = ViewStore(NS()), []
        store.add_view(rec.RunButtons())
        live = discord.ui.View()
        b = discord.ui.Button(custom_id="run:submit")

        async def cb(i):
            hits.append(i)
        b.callback = cb
        live.add_item(b)
        store.add_view(live, 60)
        i = click("run:submit", post())
        store.dispatch_view(2, "run:submit", i)
        await asyncio.sleep(0.05)
        assert hits == [i] and not i.response.sent
    run(go())


def test_edit_rules_after_restart(db):
    async def go():
        other = click("run:edit", post(), user=8)
        await rec.handle_edit(other)
        assert "Only the person" in other.response.sent[0]
        late = click("run:edit", post(age=timedelta(hours=25)))
        await rec.handle_edit(late)
        assert "24 hour" in late.response.sent[0]
    run(go())


def test_already_saved_run_is_not_submitted_twice(db):
    db.get_submission_by_link.return_value = ("Messer",)
    i = click("run:submit", post())
    run(rec.handle_submit(i))
    assert "already saved" in i.response.sent[0]


def cog(views=None):
    c = rec.RecoveryCog.__new__(rec.RecoveryCog)
    c.bot = NS(_connection=NS(_view_store=NS(_views=views or {}, _modals={})), user=NS(id=99))
    return c


def test_dead_pickers_and_pre_update_posts(db):
    async def go():
        listen = rec.RecoveryCog.on_interaction
        dead = click("random", post(ephemeral=True))
        await listen(cog(), dead)
        assert "expired" in dead.response.sent[0]
        old_edit = click("random", post(label="✏️ Edit"))
        await listen(cog(), old_edit)
        assert "Which field" in old_edit.response.sent[0]
        live = click("random", post(ephemeral=True))
        await listen(cog({60: {(2, "random"): 1}}), live)
        assert not live.response.sent
    run(go())


def test_scorecards_posted_while_down_get_one_prompt(monkeypatch):
    img = [NS(content_type="image/png", filename="a.png")]
    base = discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(minutes=5))

    def m(i, bot=False, ref=None, atts=img):
        return NS(id=base + i, author=NS(id=99 if bot else 7, bot=bot), attachments=atts,
                  reference=NS(message_id=base + ref) if ref else None)
    msgs = [m(1), m(2, bot=True, ref=1, atts=[]), m(3), m(4, atts=[])]

    class Ch:
        async def history(self, after=None, **k):
            for x in msgs:
                if x.id > after.id:
                    yield x
    seen = AsyncMock()
    monkeypatch.setattr(rec._db, "get_all_index_posts", AsyncMock(return_value=[["submit_watermark", str(base), ""]]))
    c = cog()
    c._channel = AsyncMock(return_value=Ch())
    c.bot.get_cog = lambda _n: NS(on_message=seen)
    run(c._prompt_missed())
    assert [x.args[0].id - base for x in seen.await_args_list] == [3]


@pytest.mark.parametrize("saved,want", [(None, "didn't save"), (("Messer",), "Your run is saved")])
def test_player_is_told_the_truth_when_finalising_breaks(monkeypatch, saved, want):
    monkeypatch.setattr(subs._db, "get_submission_by_link", AsyncMock(return_value=saved))
    original = NS(id=5, guild=NS(id=1), channel=NS(id=2), reply=AsyncMock(), author=NS(id=7))
    it = NS(followup=NS(send=AsyncMock()))
    run(subs._recover_failed_submit(it, original))
    assert want in it.followup.send.await_args.args[0]
    assert original.reply.await_count == (0 if saved else 1)


def test_save_is_retried_once(monkeypatch):
    calls = AsyncMock(side_effect=[OSError("blip"), (12, None)])
    monkeypatch.setattr(subs, "log_submission", calls)
    monkeypatch.setattr(subs.asyncio, "sleep", AsyncMock())
    assert run(subs._log_submission_retry("x")) == (12, None)


@pytest.fixture
def status(monkeypatch):
    """A channel plus the saved pointer, shared by the old and new copies of the bot."""
    posts, saved, ids = {}, {}, iter(range(1, 99))

    async def send(text, **k):
        assert not k.get("silent")      # Discord labels those "@silent"
        i = next(ids)
        posts[i] = text
        return NS(id=i)

    async def drop(i):
        posts.pop(i)

    async def save(name, a, b):
        saved[name] = (a, b)

    async def load():
        return [[k, *v] for k, v in saved.items()]
    chan = NS(send=send, get_partial_message=lambda i: NS(delete=lambda: drop(i)))
    monkeypatch.setattr(rec._db, "upsert_index_post", save)
    monkeypatch.setattr(rec._db, "get_all_index_posts", load)
    return NS(bot=NS(get_channel=lambda _i: chan), posts=posts)


def test_status_line_is_replaced_not_stacked(status):
    async def go():
        for _ in range(3):
            await rec.announce_down(status.bot)
            assert list(status.posts.values()) == [rec.DOWN_TEXT]
            assert await rec.announce_up(status.bot, every=0)
            assert list(status.posts.values()) == [rec.UP_TEXT]
    run(go())


def test_back_up_waits_for_a_late_down_notice(status):
    async def go():
        up = asyncio.create_task(rec.announce_up(status.bot, every=0.01))
        await asyncio.sleep(0.03)
        assert not status.posts
        await rec.announce_down(status.bot)
        assert await up and list(status.posts.values()) == [rec.UP_TEXT]
    run(go())


def test_no_back_up_without_a_down_or_while_leaving(status, monkeypatch):
    assert run(rec.announce_up(status.bot, checks=2, every=0)) is False
    run(rec.announce_down(status.bot))
    monkeypatch.setattr(rec, "is_shutting_down", lambda: True)
    assert run(rec.announce_up(status.bot, checks=2, every=0)) is False
    assert list(status.posts.values()) == [rec.DOWN_TEXT]
