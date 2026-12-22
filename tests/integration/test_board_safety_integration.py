"""Board-integrity regressions found in the Dec 2026 audit.

 - /dedupe_board could delete another player's legacy (link-less) row.
 - /remove_submission never gave the player's next-best run its slot back.
 - whole-server rebuilds ran without the board lock.
 - a read overlapping a write could leave stale rows cached under the new version.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.leaderboards as lbs
import utils.db as _db
from cogs.admin import AdminCog


def lb(board, player, did, score, link):
    return [board, player, did, str(score), link, "Messer"]


@pytest.fixture
def boards(fake_db, monkeypatch):
    """FakeDB plus the board WRITES these commands make, and a recording renderer."""
    async def del_one(board, link):
        for r in fake_db.leaderboard_data:
            if r[0] == board and r[4] == link:
                fake_db.leaderboard_data.remove(r)
                return

    async def del_link(link):
        hit = [r[0] for r in fake_db.leaderboard_data if r[4] == link]
        fake_db.leaderboard_data = [r for r in fake_db.leaderboard_data if r[4] != link]
        return hit

    async def upsert(board, name, did, score, link, weapon):
        fake_db.leaderboard_data = [r for r in fake_db.leaderboard_data
                                    if not (r[0] == board and r[2] == str(did))]
        fake_db.leaderboard_data.append([board, name, str(did), str(score), link, weapon])

    async def del_sub(link):
        fake_db.submissions = [r for r in fake_db.submissions if r[12] != link]

    async def records():
        return [{'Leaderboard Name': b, 'Type': t, 'Thread ID': '1', 'Message ID': '1'}
                for b, t in (("Messer", "weapon"), ("Falmire - Agatha", "map"))]
    painted = []

    async def render(guild, rec, name):
        await asyncio.sleep(0.01)                          # a real Discord edit takes time
        painted.append((name, lbs._board_lock().locked()))
    monkeypatch.setattr(_db, "delete_leaderboard_entry_by_link", del_one)
    monkeypatch.setattr(_db, "delete_leaderboard_entries_by_link", del_link)
    monkeypatch.setattr(_db, "upsert_leaderboard_entry", upsert)
    monkeypatch.setattr(_db, "delete_submission_by_link", del_sub, raising=False)
    monkeypatch.setattr(_db, "delete_peasant_run_by_link", AsyncMock(return_value=0))
    monkeypatch.setattr(lbs, "_get_lb_records", records)
    monkeypatch.setattr(lbs, "_render_board", render)
    # A Lock binds to the first loop it waits on; each test runs its own loop.
    import cogs.submissions as subs
    monkeypatch.setattr(subs, "_BOARD_LOCK", asyncio.Lock())
    fake_db.painted = painted
    return fake_db


def interaction():
    return SimpleNamespace(
        user=SimpleNamespace(id=1, roles=[], guild_permissions=SimpleNamespace(administrator=True)),
        guild=SimpleNamespace(), response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())


def test_dedupe_leaves_linkless_legacy_rows_alone(boards):
    boards.leaderboard_data = [
        lb("100 Kills", "Old Timer", "9", 130, ""),        # someone else's legacy row
        lb("100 Kills", "Alice", "1", 110, ""), lb("100 Kills", "Alice", "1", 105, ""),
        lb("100 Kills", "Alice", "1", 120, "L1"), lb("100 Kills", "Alice", "1", 120, "L1")]
    asyncio.run(lbs.LeaderboardsCog.dedupe_board.callback(None, interaction(), "100 Kills"))
    left = [(r[1], r[3]) for r in boards.leaderboard_data]
    assert ("Old Timer", "130") in left
    assert left.count(("Alice", "120")) == 1               # the true duplicate went
    assert len(left) == 4


def test_remove_submission_promotes_next_best_run(boards, make_sub, monkeypatch):
    boards.submissions = [make_sub(td=180, link="BAD"), make_sub(td=140, link="GOOD")]
    boards.leaderboard_data = [lb("Messer", "A", "1", 180, "BAD"),
                               lb("Falmire - Agatha", "A", "1", 180, "BAD")]
    import cogs.bounty as bounty
    import cogs.registry as registry
    monkeypatch.setattr(bounty, "get_active_bounty", AsyncMock(return_value=None))
    monkeypatch.setattr(registry, "create_or_update_registry_card", AsyncMock())
    it = interaction()
    asyncio.run(AdminCog.remove_submission.callback(None, it, "BAD"))
    assert "Submission removed" in it.followup.send.await_args.args[0]
    assert {(r[0], r[3], r[4]) for r in boards.leaderboard_data} == {
        ("Messer", "140", "GOOD"), ("Falmire - Agatha", "140", "GOOD")}
    assert {n for n, _ in boards.painted} == {"Messer", "Falmire - Agatha"}


def test_whole_server_rebuild_holds_lock_but_releases_between_boards(boards, make_sub):
    boards.submissions = [make_sub(td=140, link="GOOD")]
    seen = []

    async def go():
        async def submission():                            # a run arriving mid-rebuild
            async with lbs._board_lock():
                seen.append(len(boards.painted))
        rebuild = asyncio.create_task(lbs.rebuild_boards_locked(SimpleNamespace()))
        await asyncio.sleep(0)
        await asyncio.gather(rebuild, submission())
        return rebuild.result()
    summary = asyncio.run(go())
    assert sorted(summary['changed_boards']) == ["Falmire - Agatha", "Messer"]
    assert all(locked for _, locked in boards.painted)
    assert seen and seen[0] < 2                            # didn't wait for every repaint


def test_cache_refuses_rows_read_before_a_write():
    ver = _db.data_version('t')
    _db._cache_invalidate('t')                             # a write lands mid-read
    _db._cache_set('t', ['old'], ver)
    assert _db._cache_get('t') is None
    _db._cache_set('t', ['new'], _db.data_version('t'))
    assert _db._cache_get('t') == ['new']


def test_writers_invalidate_again_after_the_write():
    @_db._invalidates('t2')
    async def write():
        _db._cache_invalidate('t2')
        _db._cache_set('t2', ['old'], _db.data_version('t2'))   # a read inside the gap
    asyncio.run(write())
    assert _db._cache_get('t2') is None
