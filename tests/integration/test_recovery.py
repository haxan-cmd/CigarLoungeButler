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


def test_retired_notice_is_removed_even_if_posted_late(monkeypatch):
    saved, deleted = {"bot_status": ("up", "1")}, []

    async def load():
        return [[k, *v] for k, v in saved.items()]

    async def save(name, a, b):
        saved[name] = (a, b)

    async def drop(i):
        deleted.append(i)
        if i == 1:
            saved["bot_status"] = ("down", "2")      # the outgoing copy posts one more
    chan = NS(get_partial_message=lambda i: NS(delete=lambda: drop(i)))
    monkeypatch.setattr(rec._db, "get_all_index_posts", load)
    monkeypatch.setattr(rec._db, "upsert_index_post", save)
    bot = NS(get_channel=lambda _i: chan)
    run(rec.remove_status_notice(bot, checks=4, every=0))
    assert deleted == [1, 2] and saved["bot_status"] == ("", "")
    run(rec.remove_status_notice(bot, checks=4, every=0))
    assert deleted == [1, 2]


@pytest.mark.parametrize("case", ["old embed", "recorded", "none"])
def test_lounge_card_is_updated_in_place(monkeypatch, case):
    import cogs.favourites as fav
    monkeypatch.setenv("LAB_BASE_URL", "thecigarlounge.app")
    monkeypatch.setattr(fav, "is_mod", lambda _i: True)
    old = NS(id=5, author=NS(id=99), embeds=[NS(url="https://thecigarlounge.app")], edit=AsyncMock())
    save = AsyncMock()
    monkeypatch.setattr(fav._db, "get_all_index_posts", AsyncMock(
        return_value=[["lounge_card", "2", "5"]] if case == "recorded" else []))
    monkeypatch.setattr(fav._db, "upsert_index_post", save)
    new = NS(id=6, pin=AsyncMock())
    chan = NS(id=2, pins=AsyncMock(return_value=[old] if case == "old embed" else []),
              fetch_message=AsyncMock(return_value=old), send=AsyncMock(return_value=new))
    it = NS(channel=chan, client=NS(user=NS(id=99)), response=NS(send_message=AsyncMock()),
            followup=NS(send=AsyncMock()))
    cog = next(c for c in vars(fav).values() if isinstance(c, type) and hasattr(c, "setup_lounge"))
    run(cog.setup_lounge.callback(NS(), it))
    assert (old.edit.await_count, chan.send.await_count) == ((0, 1) if case == "none" else (1, 0))
    assert save.await_args.args == ("lounge_card", "2", "6" if case == "none" else "5")


def test_lounge_card_is_a_valid_discord_layout():
    import cogs.favourites as fav

    async def go():
        view, image = fav._lounge_card("https://thecigarlounge.app")
        box = view.to_components()[0]
        assert [c["type"] for c in box["components"]] == [12, 10, 1]     # banner, text, buttons
        assert all(b["url"].startswith("https://thecigarlounge.app/") for b in box["components"][2]["components"])
        assert image.filename in box["components"][0]["items"][0]["media"]["url"]
    run(go())


def test_a_stall_says_where_it_was(monkeypatch):
    from utils.helpers import run_capped

    async def edit_board():
        await asyncio.sleep(30)

    async def outer():
        await edit_board()

    async def quick():
        return 7

    async def go():
        assert await run_capped(quick(), 5) == 7
        with pytest.raises(asyncio.TimeoutError, match="outer.*edit_board"):
            await run_capped(outer(), 0.05)
    run(go())


def test_daily_jobs_do_not_repeat_on_every_restart(status_db):
    from utils.helpers import daily_job_due
    assert run(daily_job_due("x")) is True
    assert run(daily_job_due("x")) is False
    assert run(daily_job_due("y")) is True
    assert run(daily_job_due("x", hours=0)) is True


@pytest.fixture
def status_db(monkeypatch):
    saved = {}

    async def save(name, a, b):
        saved[name] = (a, b)

    async def load():
        return [[k, *v] for k, v in saved.items()]
    monkeypatch.setattr(rec._db, "upsert_index_post", save)
    monkeypatch.setattr(rec._db, "get_all_index_posts", load)


def test_rate_limited_board_is_redrawn_later(monkeypatch):
    import cogs.leaderboards as lbs
    drawn = AsyncMock()
    monkeypatch.setattr(lbs, "_render_board", drawn)
    monkeypatch.setattr(lbs, "_get_lb_records", AsyncMock(return_value=[
        {"Thread ID": "5", "Leaderboard Name": "Messer"}, {"Thread ID": "6", "Leaderboard Name": "Maul"}]))
    thread = NS(id=5, archived=False, fetch_message=AsyncMock(side_effect=discord.RateLimited(0.01)))

    async def go():
        monkeypatch.setattr(subs, "_BOARD_LOCK", asyncio.Lock())
        assert await lbs._sync_board_messages(thread, [discord.Embed(title="x")], [9]) == [9]
        await asyncio.sleep(0.02)
        await lbs.repaint_rate_limited(NS())
        await lbs.repaint_rate_limited(NS())
    run(go())
    assert [c.args[2] for c in drawn.await_args_list] == ["Messer"]
