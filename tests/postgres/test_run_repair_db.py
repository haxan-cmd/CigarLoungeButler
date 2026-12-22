"""A run cut off by a restart is finished from its saved row, exactly once."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tests.postgres import test_reset_boards_db as base
pytestmark = base.pytestmark

import cogs.leaderboards as lbs
import cogs.recovery as rec
import cogs.registry as reg
import cogs.submissions as subs
import utils.db as db

LINK = "https://discord.com/channels/1/2/900"


class Msg:
    def __init__(self, channel, mid=900, embeds=(), ref=None, content="messer"):
        self.channel, self.id, self.embeds, self.content = channel, mid, list(embeds), content
        self.guild, self.author = channel.guild, NS(id=99)
        self.reference = NS(message_id=ref) if ref else None
        self.reactions, self.added = [], []

    async def add_reaction(self, e):
        self.added.append(e)

    async def remove_reaction(self, *a):
        pass

    async def reply(self, embed=None, **k):
        m = Msg(self.channel, 901, [embed], ref=self.id)
        self.channel.msgs[901] = m
        return m

    async def edit(self, embed=None, **k):
        self.embeds = [embed]


class Channel:
    def __init__(self, guild):
        self.guild, self.id = guild, 2
        self.msgs = {900: Msg(self)}

    async def fetch_message(self, mid):
        return self.msgs[mid]

    async def history(self, **k):
        for m in list(self.msgs.values()):
            if m.id > 900:
                yield m


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(lbs, "_render_board", AsyncMock())
    monkeypatch.setattr(lbs, "_sync_board_messages", AsyncMock(return_value=[1]))
    card = AsyncMock()
    monkeypatch.setattr(reg, "create_or_update_registry_card", card)
    monkeypatch.setattr(subs, "_faction_crest", lambda *a: "")
    member = NS(id=2, display_name="P2")
    guild = NS(id=1, get_member=lambda _i: member, get_channel=lambda _i: chan)
    chan = Channel(guild)
    return NS(guild=guild, chan=chan, card=card, bot=NS(user=NS(id=99)))


async def save(td, k, age=10, **kw):
    when = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=age)
    return await db.add_submission(
        when, "P2", 2, "Messer", "Raider", "Falmire", "Agatha", td, k, 5, False,
        kw.pop("feats", "None"), LINK, score=kw.pop("score", 9000), team_kill_share=20.0,
        team_total_kills=400, enemy_total_kills=700, **kw)


async def on_board(board):
    return [r for r in await db.get_leaderboard_by_board(board) if r[4] == LINK]


def test_cut_off_run_is_finished(monkeypatch, world):
    async def go():
        async with base.database(monkeypatch) as c:
            rid = await save(300, 130, feats="100 Kills, 200 Takedowns", score=30000)
            assert not await on_board("Messer")
            rows = await db.get_unfinished_submissions()
            assert [int(r[23]) for r in rows] == [rid]
            await rec.repair_run(world.bot, world.guild, rows[0])

            for b in ("Messer", "Messer Kills", "Falmire - Agatha", "Score", "100 Kills"):
                assert len(await on_board(b)) == 1, b
            feats = await c.fetchval("SELECT feats FROM submissions WHERE id=$1", rid)
            tags = [f.strip() for f in feats.split(",")]
            assert tags.count("High Score") == 1 and tags.count("Score") == 1
            post = world.chan.msgs[901].embeds[0]
            assert post.title == "Run Submitted"                     # not "(edited)"
            assert "300 TD / 130 K / 5 D" in post.description
            assert "+1 High Score" in post.description and "*messer*" in post.description
            assert "lobby (" in post.description
            assert world.card.await_count == 1
            assert await db.get_unfinished_submissions() == []

            # Again (e.g. killed right before the finished flag): same boards, same marks.
            row = await db.get_full_submission_by_link(LINK)
            await rec.repair_run(world.bot, world.guild, row)
            for b in ("Messer", "Score", "100 Kills"):
                assert len(await on_board(b)) == 1, b
            again = await c.fetchval("SELECT feats FROM submissions WHERE id=$1", rid)
            assert sorted(f.strip() for f in again.split(",")) == sorted(tags)
            assert len(world.chan.msgs) == 2                         # edited, not reposted
    asyncio.run(go())


def test_ordinary_run_gains_no_high_score(monkeypatch, world):
    async def go():
        async with base.database(monkeypatch) as c:
            rid = await save(61, 11, score=10)
            await rec.repair_run(world.bot, world.guild, (await db.get_unfinished_submissions())[0])
            assert "High Score" not in await c.fetchval("SELECT feats FROM submissions WHERE id=$1", rid)
            assert not await on_board("Messer")
    asyncio.run(go())


def test_only_settled_unfinished_runs_are_picked_up(monkeypatch, world):
    async def go():
        async with base.database(monkeypatch):
            assert await db.get_unfinished_submissions() == []        # old rows count as finished
            rid = await save(100, 50, age=1)
            assert await db.get_unfinished_submissions() == []        # may still be running
            await db.set_submission_finished(rid, True)
            assert await db.get_unfinished_submissions(0) == []
    asyncio.run(go())


def test_interrupted_edit_is_left_for_repair(monkeypatch, world):
    async def go():
        async with base.database(monkeypatch):
            rid = await save(100, 50)
            await db.set_submission_finished(rid, True)
            view = rec.build_edit_view(await db.get_full_submission_by_link(LINK), NS(id=2, display_name="P2"),
                                       world.chan.msgs[900], None)
            monkeypatch.setattr(subs, "_apply_edit_inner", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await subs._apply_edit(NS(response=NS(defer=AsyncMock())), view)
            assert len(await db.get_unfinished_submissions()) == 1
            assert not subs._inflight_rows and not subs._bg_task_refs
    asyncio.run(go())
