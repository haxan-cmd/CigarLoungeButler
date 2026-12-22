"""The card / web profile must show board titles on the player who actually holds them.

Regression: registry.py kept its own copy of the title rules. It took the first ten
rows of each board without sorting by score and skipped the weapon Kills boards, so
Grand Marshal / Weapons Master showed on the wrong player's profile.
"""
import asyncio
import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import utils.db as _db
import cogs.favourites as fav
from cogs.registry import get_butler_titles_for_player

_WEAPONS = ["Messer", "Maul", "Longsword", "Greatsword", "Poleaxe", "Warhammer",
            "Axe", "Mace", "Spear", "Halberd"]


def lb(board, player, did, score):
    return [board, player, did, str(score), "l", ""]


def test_titles_follow_the_real_holder(fake_db, monkeypatch):
    async def _none(*a, **k):
        return None

    async def _names():
        return {"alice": "1", "bob": "2"}
    monkeypatch.setattr(_db, "get_current_season", _none)
    monkeypatch.setattr(_db, "get_name_to_id_map", _names)
    monkeypatch.setattr(fav, "_STATS_MEMO", {})
    fake_db.players = [["1", "Alice"], ["2", "Bob"]]
    rows = []
    # Alice: ten takedown boards. The old copy counted only these and crowned her.
    for w in _WEAPONS:
        rows.append(lb(w, "Alice", "1", 100))
    # Bob: nine takedown + nine Kills boards = 18, so he is the real Weapons Master.
    for w in _WEAPONS[:9]:
        rows += [lb(w, "Bob", "2", 200), lb(w + " Kills", "Bob", "2", 90)]
    fake_db.leaderboard_data = rows

    async def go():
        return (await get_butler_titles_for_player("1"), await get_butler_titles_for_player("2"))
    alice, bob = asyncio.run(go())
    assert not any("Weapons Master" in t for t in alice)
    assert any("Weapons Master" in t for t in bob)
