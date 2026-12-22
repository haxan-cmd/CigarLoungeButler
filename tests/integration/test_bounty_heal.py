"""Bounty credit a restart or timeout cut off is given back, once, with the completion."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
import cogs.bounty as b
from tests.integration.conftest import run

NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def ago(minutes):
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def bounty(monkeypatch, fake_db, make_sub):
    b._BOUNTY_LOCK = asyncio.Lock()
    state = {"weapons": {"Messer": {"current": 0, "total": 3}}, "completions": [], "bonus_completions": []}
    progress, gp, pings = {}, [], []

    async def bounties():
        await asyncio.sleep(0)
        r = [""] * 17
        r[0], r[1], r[4], r[7], r[8], r[9] = "War", "5", json.dumps(state["weapons"]), \
            json.dumps(state["completions"]), "TRUE", "6"
        r[14], r[15], r[16] = ago(60 * 24 * 3), "1", json.dumps(state["bonus_completions"])
        return [r]

    async def field(_id, k, v):
        await asyncio.sleep(0)
        if k in state:
            state[k] = json.loads(v)

    async def players():
        await asyncio.sleep(0)
        return [["War", d, *v] for d, v in progress.items()]

    async def upsert(_t, did, name, post, prog):
        await asyncio.sleep(0)
        progress[did] = (name, post, prog)

    async def recent(minutes):
        return sorted({(s[2], s[1]) for s in fake_db.submissions})

    async def season():
        return {"id": 1}

    async def award(_s, name, pts, *a, **k):
        gp.append((name, pts))

    async def send(msg, **k):
        pings.append(msg)

    async def noop(*a, **k):
        return None

    for n, f in dict(get_all_bounties=bounties, update_bounty_field=field, get_all_bounty_players=players,
                     upsert_bounty_player=upsert, get_recent_submitter_ids=recent,
                     get_current_season=season, award_season_bonus=award).items():
        monkeypatch.setattr(b._db, n, f)
    monkeypatch.setattr(b, "refresh_bounty_boards", noop)
    monkeypatch.setattr(b, "update_progress_board", noop)
    guild = NS(get_channel=lambda i: NS(send=send) if i == 5 else None,
               get_role=lambda i: NS(mention="@b"), get_member=lambda i: None)

    def add(did, minutes, **kw):
        fake_db.submissions.append(make_sub(did=did, name=f"P{did}", ts=ago(minutes), **kw))

    def stored(did):
        return json.loads(progress[did][2]).get("Messer", 0) if did in progress else 0
    return NS(guild=guild, add=add, stored=stored, state=state, gp=gp, pings=pings,
              heal=lambda: b.heal_missed_credits(guild, 120),
              credit=lambda did: b.update_bounty(guild, "Messer", f"P{did}", int(did), 120))


def test_lost_credit_is_restored_and_completes_once(bounty):
    async def go():
        bounty.add("1", 60); await bounty.credit("1")
        bounty.add("1", 40)                             # credit lost
        bounty.add("1", 20); await bounty.credit("1")
        assert bounty.stored("1") == 2
        assert await bounty.heal() == ["P1"]
        assert await bounty.heal() == []
    run(go())
    assert bounty.stored("1") == 3 and bounty.state["weapons"]["Messer"]["current"] == 3
    assert len(bounty.state["completions"]) == 1 and len(bounty.gp) == 1 and len(bounty.pings) == 1


def test_fresh_run_is_left_to_its_own_credit(bounty):
    async def go():
        bounty.add("1", 1)
        assert await bounty.heal() == []
        await bounty.credit("1")
        await bounty.heal()
    run(go())
    assert bounty.stored("1") == 1


def test_completion_cut_off_after_progress_saved(bounty):
    async def go():
        for m in (60, 40, 20):
            bounty.add("1", m)
        await b.save_player_bounty_progress("War", "1", "P1", None, {"Messer": 3})
        assert await bounty.heal() == ["P1"]
    run(go())
    assert len(bounty.state["completions"]) == 1


def test_resubmits_and_low_runs_are_not_healed(bounty):
    bounty.add("1", 60, feats="Resubmit")
    bounty.add("1", 50, td=99)
    assert run(bounty.heal()) == [] and bounty.stored("1") == 0


def test_simultaneous_credits_do_not_overwrite_each_other(bounty):
    async def go():
        for d in ("1", "2"):
            bounty.add(d, 1)
        await asyncio.gather(bounty.credit("1"), bounty.credit("2"), bounty.credit("1"))
    run(go())
    assert bounty.stored("1") == 2 and bounty.stored("2") == 1
    assert bounty.state["weapons"]["Messer"]["current"] == 3
