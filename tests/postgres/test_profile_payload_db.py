"""The web profile builds from a real database, and its numbers agree with the runs."""
import asyncio
import json

from tests.postgres import test_reset_boards_db as base
pytestmark = base.pytestmark

import cogs.registry as reg


def test_profile_payload(monkeypatch):
    async def go():
        async with base.database(monkeypatch) as c:
            monkeypatch.setitem(reg._LOUNGE_MEMO, "data", None)
            p = await reg.build_profile_payload("P2", "2")
            json.dumps(p)
            want = await c.fetchrow(
                "SELECT SUM(takedowns) td, ROUND(AVG(score) FILTER (WHERE NOT vip)) s, MAX(score) best FROM submissions WHERE discord_id='2'")
            assert p["career"]["total_td"] == want["td"]
            assert p["career"]["avg_score"] == int(want["s"]) and p["percentiles"]["avg_score"]["of"] == 15
            assert p["best_score"]["value"] == want["best"]
            assert p["sides"] is None          # both sample maps are the same side
            assert all(w["vs_lounge"] is not None for w in p["weapon_usage"] if w["runs"] >= 5)
            # A player with no runs at all (legacy board scores only) still gets a page.
            q = await reg.build_profile_payload("P16", "16")
            assert q["best_score"] is None and q["sides"] is None and q["weapon_usage"] == []
    asyncio.run(go())
