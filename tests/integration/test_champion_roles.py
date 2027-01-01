"""The Champion roles against a stand-in server."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.champions as cc
from tests.integration.test_ranged_roles import Server
from tests.test_champions import REST, board


def test_champions_come_and_go(monkeypatch):
    rows, saved, server = [], {}, Server()

    async def data():
        return rows

    async def posts():
        return [[k, v, ''] for k, v in saved.items()]

    async def upsert(k, v, _m):
        saved[k] = v
    ver = [0]
    for n, f in (('get_all_leaderboard_data', data), ('get_all_index_posts', posts),
                 ('upsert_index_post', upsert), ('data_version', lambda *_a: ver[0])):
        monkeypatch.setattr(cc._db, n, f)
    bot = NS(get_guild=lambda _i: server)

    async def tick(new, cog=None):
        rows[:] = new
        ver[0] += 1
        await cc.ChampionsCog._sync(cog or cc.ChampionsCog(bot))

    async def go():
        await tick(board('Messer', {'1': 160}, {'1': 90}))                          # too few players
        assert not server.roles and not server.said
        await tick(board('Messer', {'1': 160, **REST}, {'1': 90, **REST}))
        assert server.has(1) == ['Messer Champion'] and 'Syl' in server.said[0] and '160' in server.said[0]
        await tick(board('Messer', {'2': 170, '1': 160, **REST}, {'2': 95, '1': 90, **REST}))
        assert server.has(2) == ['Messer Champion'] and server.has(1) == []
        assert 'Cuz' in server.said[1] and 'Syl' in server.said[1]
        await tick(board('Messer', {'2': 170, **REST}, {'3': 99, **REST}))          # split: nobody
        assert server.has(2) == [] and len(server.said) == 2 and len(server.roles) == 1
        await tick(board('Messer', {'2': 170, **REST}, {'2': 101, **REST}))
        assert server.has(2) == ['Messer Champion'] and len(server.said) == 3 and len(server.roles) == 1
        await tick([])                                                              # a yearly reset
        assert server.has(2) == ['Messer Champion'] and len(server.said) == 3
        await tick(board('Messer', {'404': 170, **REST}, {'404': 101, **REST}))     # they left the server
        assert server.has(2) == [] and len(server.said) == 3
        many = [r for w in ('Maul', 'Axe', 'Glaive') for r in board(w, {'3': 100, **REST}, {'3': 80, **REST})]

        make, server.create_role = server.create_role, None                         # Discord says no
        cog = cc.ChampionsCog(bot)
        with pytest.raises(TypeError):
            await tick(many, cog)
        assert len(server.said) == 3
        server.create_role = make
        await cc.ChampionsCog._sync(cog)                                            # tried again
        assert server.has(3) == ['Axe Champion', 'Glaive Champion', 'Maul Champion']
        assert len(server.said) == 4 and server.said[3].count('Foo') == 3
        assert json.loads(saved['champion_roles'])['held']['Maul'] == '3'
    asyncio.run(go())
