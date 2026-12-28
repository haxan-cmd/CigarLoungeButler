"""The ranged roles against a stand-in server."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.ranged as cr
from tests.test_ranged import runs


class Role:
    managed = False

    def __init__(self, server, rid, name):
        self.server, self.id, self.name = server, rid, name

    @property
    def members(self):
        return [m for m in self.server.people if self in m.roles]


class Member:
    def __init__(self, uid, name):
        self.id, self.display_name, self.roles = uid, name, []

    async def add_roles(self, r, reason=None):
        self.roles.append(r)

    async def remove_roles(self, r, reason=None):
        self.roles.remove(r)


class Server:
    def __init__(self):
        self.roles, self.said = [], []
        self.people = [Member(1, 'Syl'), Member(2, 'Cuz'), Member(3, 'Foo')]

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    def get_member(self, uid):
        return next((m for m in self.people if m.id == uid), None)

    async def create_role(self, name, permissions, **_k):
        assert permissions.value == 0
        self.roles.append(Role(self, 100 + len(self.roles), name))
        return self.roles[-1]

    def get_channel(self, _i):
        async def send(text, allowed_mentions):
            assert not allowed_mentions.users
            self.said.append(text)
        return NS(send=send)

    def has(self, uid):
        return sorted(r.name for r in self.get_member(uid).roles)


def test_backfill_is_silent_then_new_ones_are_announced(monkeypatch):
    subs, saved, server = [], {}, Server()
    subs += runs('1', 'Bow', 4) + runs('2', 'Javelin', 3) + runs('3', 'Bow', 2) + runs('77', 'Bow', 9)[:0]

    async def get_subs():
        return subs

    async def players():
        return [['1', 'Syl'], ['2', 'Cuz'], ['3', 'Foo']]

    async def names():
        return {}

    async def posts():
        return [[k, v, ''] for k, v in saved.items()]

    async def upsert(k, v, _m):
        saved[k] = v
    for n, f in (('get_all_submissions', get_subs), ('get_all_players', players), ('get_name_to_id_map', names),
                 ('get_all_index_posts', posts), ('upsert_index_post', upsert)):
        monkeypatch.setattr(cr._db, n, f)
    monkeypatch.setattr(cr._db, 'data_version', lambda *_a: len(subs))
    cog = cr.RangedCog(NS(get_guild=lambda _i: server))

    async def go():
        tick = cr.RangedCog._sync
        await tick(cog)
        assert server.said == [] and len(server.roles) == 2
        assert server.has(1) == ['Ranged Connoisseur', 'Ranged Enjoyer'] and server.has(2) == ['Ranged Enjoyer'] and server.has(3) == []
        subs.extend(runs('3', 'Bow', 1))
        await tick(cog)
        assert len(server.said) == 1 and 'Foo' in server.said[0] and server.has(3) == ['Ranged Enjoyer']
        subs.extend(runs('2', 'Javelin', 2))
        cog2 = cr.RangedCog(cog.bot)                       # after a restart
        await tick(cog2)
        await tick(cog2)
        assert len(server.said) == 2 and 'Cuz' in server.said[1] and 'Syl' in server.said[1]
        assert server.has(2) == ['Ranged Connoisseur', 'Ranged Enjoyer'] and server.has(1) == ['Ranged Enjoyer']
        del subs[:]                                        # runs removed: the lower role stays
        await tick(cog2)
        assert server.has(1) == ['Ranged Enjoyer'] and len(server.roles) == 2 and len(server.said) == 2
        assert json.loads(saved['ranged_roles'])['top'] == '2'
    asyncio.run(go())
