"""/reset_boards end to end on a real Postgres: nothing a player earned may be lost."""
import asyncio
import os
import random
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL not configured")
pytest.importorskip("discord")
asyncpg = pytest.importorskip("asyncpg")

import cogs.leaderboards as lbs
import cogs.registry as reg
import cogs.submissions as subs_cog
import cogs.favourites as fav
import config
import utils.db as db

WEAPONS = ["Messer", "Maul", "Rapier", "Mace"]
MAPS = [("Falmire", "Agatha"), ("Lionspire", "Mason")]


@asynccontextmanager
async def database(monkeypatch):
    """A throwaway database with the bot's schema and a season of runs in it."""
    admin = await asyncpg.connect(URL)
    await admin.execute("DROP DATABASE IF EXISTS reset_boards_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE reset_boards_test")
    await admin.close()
    c = await asyncpg.connect(URL, database="reset_boards_test")
    await c.execute(Path("schema.sql").read_text(encoding="utf-8"))
    pool = await asyncpg.create_pool(URL, database="reset_boards_test", min_size=1, max_size=5)
    monkeypatch.setattr(db, "_pool", pool)
    monkeypatch.setattr(db, "_cache", {})
    monkeypatch.setattr(subs_cog, "_BOARD_LOCK", asyncio.Lock())
    monkeypatch.setattr(fav, "_STATS_MEMO", {})
    await db._ensure_schema()
    await db.season_init()
    rng, rows = random.Random(5), []
    t0 = datetime(2026, 6, 1)
    for i in range(600):
        p, (m, f) = rng.randint(1, 15), rng.choice(MAPS)
        td = rng.randint(60, 230)
        k = rng.randint(10, min(td, 125))
        rows.append((t0 + timedelta(hours=i), f"P{p}", str(p), rng.choice(WEAPONS), "Raider", m, f,
                     td, k, 5, i % 7 == 0, "100 Kills" if k >= 100 else "None", f"r{i}",
                     rng.randint(5000, 25000)))
    await c.copy_records_to_table("submissions", records=rows, columns=[
        "submitted_at", "player_name", "discord_id", "weapon", "subclass", "map", "faction",
        "takedowns", "kills", "deaths", "vip", "feats", "message_link", "score"])
    await c.copy_records_to_table("players", records=[(str(p), f"P{p}", []) for p in range(1, 17)],
                                  columns=["discord_id", "player_name", "igns"])
    boards = [(w, "weapon") for w in WEAPONS] + [(w + " Kills", "weapon") for w in WEAPONS]
    boards += [(f"{m} - {f}", "map") for m, f in MAPS] + [("Score", "feat"), ("100 Kills", "feat")]
    await c.copy_records_to_table("leaderboards", records=[(b, "1", "1" * 18, t) for b, t in boards],
                                  columns=["board_name", "thread_id", "message_ids", "board_type"])
    # Legacy scores with no run behind them: P16 has nothing BUT these.
    legacy = [("Messer", "P16", "16", 400, "", "Messer"), ("Maul Kills", "P16", "16", 180, "", "Maul"),
              ("Rapier", "Ghost", "", 390, "", "Rapier")]
    best = {}
    for r in rows:
        best[r[2]] = max(best.get(r[2], (0, r)), (r[13], r))
        if r[8] >= 100:
            legacy.append(("100 Kills", r[1], r[2], r[8], r[12], r[3]))
    legacy += [("Score", r[1], r[2], s, r[12], r[3]) for s, r in best.values()]
    await c.copy_records_to_table("leaderboard_data", records=legacy, columns=[
        "board_name", "player_name", "discord_id", "score", "message_link", "weapon"])
    await lbs.rebuild_score_boards(NS(), render=False)
    try:
        yield c
    finally:
        await c.close()
        await pool.close()


async def careers():
    """Everything that must survive a reset, for every player."""
    out = {}
    for p in range(1, 17):
        pb = await reg.get_personal_bests(str(p))
        _, feats, counts, _ = await reg.get_feats_for_player(str(p))
        out[p] = (await reg.calculate_weapon_marks_for_player(str(p)),
                  {k: pb[k] for k in ("kills", "td", "lethality", "hundos", "total_subs")},
                  sorted(feats), counts)
    return out


async def live():
    db._cache.clear()
    return sorted(tuple(r) for r in await db.get_all_leaderboard_data())


def scores(rows, board):
    return sorted((int(r[3]) for r in rows if r[0] == board), reverse=True)


async def add_run(c, link, td, k, when, feats="None", did="2", weapon="Messer", score=9000):
    await c.execute(
        "INSERT INTO submissions (submitted_at,player_name,discord_id,weapon,subclass,map,faction,"
        "takedowns,kills,deaths,vip,feats,message_link,score) VALUES "
        "($1,$2,$3,$4,'Raider','Falmire','Agatha',$5,$6,5,false,$7,$8,$9)",
        when, "P" + did, did, weapon, td, k, feats, link, score)
    db._cache_invalidate("submissions")


async def place(link, td, k, feats=(), did="2", score=9000):
    it = NS(guild=NS(), user=NS(id=int(did)))
    return await lbs.update_leaderboards(it, "Messer", "Falmire", "Agatha", td, k, 5, False,
                                         list(feats), "P" + did, link, score=score)


def test_reset_and_undo(monkeypatch):
    monkeypatch.setattr(lbs, "_render_board", AsyncMock())
    monkeypatch.setattr(fav, "refresh_all_time_titles_board", AsyncMock())
    monkeypatch.setattr(lbs, "_sync_board_messages", AsyncMock(return_value=[1]))
    replies, backup = [], AsyncMock(return_value="b.gz")

    async def edit(content=None):
        replies.append(content)
    it = NS(user=NS(id=1, roles=[], guild_permissions=NS(administrator=True)),
            guild=NS(get_channel=lambda *_: NS()), channel=NS(send=AsyncMock()),
            response=NS(defer=AsyncMock(), send_message=AsyncMock()), edit_original_response=edit)
    cog = NS(bot=NS(get_cog=lambda _n: NS(_run_backup=backup)))

    async def reset(**kw):
        replies.clear()
        await lbs.LeaderboardsCog.reset_boards.callback(cog, it, "2026", **kw)
        return replies[-1]

    async def go():
        async with database(monkeypatch) as c:
            before, had = await live(), await careers()
            web = await lbs.build_boards_payload()
            assert "All-time record" not in str((await lbs._rated_embeds("Messer", [], False))[0].to_dict())   # never reset

            # Preview, and a failed backup, change nothing.
            assert "Preview" in await reset()
            backup.return_value = None
            assert "not changed" in await reset(confirm=True)
            assert await live() == before and not await db.list_board_archives()
            backup.return_value = "b.gz"

            assert "Done" in await reset(confirm=True), replies
            now = await live()
            assert {r[0] for r in now} == {"100 Kills"}                       # feat board untouched
            assert scores(now, "100 Kills") == scores(before, "100 Kills")
            assert await careers() == had                                     # marks, bests, feats
            import json
            assert json.loads(await db.get_board_archive("2026")) == json.loads(json.dumps(web))
            assert "already an archive" in await reset(confirm=True)

            # The daily rebuild must not refill the boards from old runs.
            await lbs.rebuild_boards_locked(NS())
            assert await live() == now
            assert (await lbs.build_boards_payload()).keys() == {"100 Kills"}

            # A new run takes #1; an edit to an old run and a resubmit stay off.
            t = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=5)
            await add_run(c, "new", 120, 60, t)
            assert ("Messer", 1) in (await place("new", 120, 60))[1]
            await place("r3", 229, 101, did="3")
            await add_run(c, "re", 225, 90, t, feats="Resubmit", did="4")
            await place("re", 225, 90, feats=["Resubmit"], did="4")
            await lbs.rebuild_boards_locked(NS())
            now = await live()
            for b, want in (("Messer", [120]), ("Messer Kills", [60]), ("Falmire - Agatha", [120]), ("Score", [9000])):
                assert scores(now, b) == want, b
            pay = await lbs.build_boards_payload()
            assert [k["link"] for k in pay["Falmire"]["factions"][0]["kills"]] == ["new"]
            top = (await lbs.build_alltime_boards_payload())["Messer"]["entries"][0]
            assert (top["name"], top["score"]) == ("P16", 400)

            # Each board says its year and its all-time record; feat boards say neither.
            monkeypatch.setenv("LAB_BASE_URL", "lounge.test")
            async def drawn(board, is_map=False):
                rows = [{"player": r[1], "did": r[2], "score": int(r[3]), "link": r[4]} for r in await live() if r[0] == board]
                return (await lbs._rated_embeds(board, rows, is_map))[-1].to_dict()
            year = str((datetime.now(timezone.utc) + timedelta(days=14)).year)
            d = await drawn("Messer")
            f = next(x for x in d["fields"] if x["name"] == "All-time record")
            assert d["title"].endswith(year) and "**400** by P16" in f["value"]
            assert "https://lounge.test/lab?view=weaponboards&board=Messer&set=All-time" in f["value"]
            f = next(x for x in (await drawn("Maul Kills"))["fields"] if x["name"] == "All-time record")
            assert "**180** by P16" in f["value"] and "board=Maul&" in f["value"]
            d = await drawn("Falmire - Agatha", True)
            f = next(x for x in d["fields"] if x["name"] == "All-time records")
            assert d["description"].startswith(f"**Takedowns \u00b7 {year}**") and f"**Kills \u00b7 {year}**" in d["description"]
            assert f"Takedowns: **{scores(before, 'Falmire - Agatha')[0]}**" in f["value"] and "\nKills: **" in f["value"]
            assert "view=feats&board=Score" in str(await drawn("Score"))
            assert "All-time" not in str(await drawn("100 Kills"))

            # Undo: every old entry is back, one row per player, better new scores kept.
            assert "Done" in await reset(undo=True, confirm=True), replies
            after = await live()
            assert not await db.list_board_archives() and not await db.get_archived_board_rows()
            for b in {r[0] for r in before} - {"100 Kills"}:
                assert scores(after, b)[:10] == scores(before, b)[:10] or b in ("Messer", "Messer Kills", "Falmire - Agatha"), b
                ids = [r[2] or r[1] for r in after if r[0] == b]
                assert len(ids) == len(set(ids)), b
            assert scores(after, "Messer")[0] == 400
    asyncio.run(go())
