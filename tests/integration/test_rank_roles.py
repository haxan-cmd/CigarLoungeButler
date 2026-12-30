"""Bounty completions upgrade the rank role, going forward only."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.ladder as ld
import cogs.registry as reg

NAMES = ['@everyone', 'Guest', 'Loungers', 'Regulars', 'Insiders', 'Made Man', 'High Roller', 'Kingpin', 'Legend']


class Member:
    def __init__(self, uid, *roles):
        self.id, self.display_name, self.roles, self.fail = uid, f'P{uid}', list(roles), False

    async def add_roles(self, role, reason=None):
        if self.fail:
            raise RuntimeError('rate limited')
        self.roles.append(role)


def test_going_forward_only(monkeypatch):
    R = {n: NS(name=n, managed=False) for n in NAMES}
    new, vet, over, gone = Member(1, R['Loungers']), Member(2, R['Loungers'], R['Regulars']), Member(3, R['Made Man']), 9
    behind = Member(4, R['Insiders'])
    people = {m.id: m for m in (new, vet, over, behind)}
    said, saved = [], {}

    async def send(text, **_k):
        said.append(text)
    guild = NS(roles=list(R.values()), get_member=people.get, get_channel=lambda _i: NS(send=send))
    done, total = {'7': [2, 4]}, {'1': 0, '2': 1, '3': 0, '4': 5, '9': 0}

    async def bounties():
        return [['T'] + [''] * 6 + [json.dumps([{'id': str(d)} if d % 2 else str(d) for d in ids])] + [''] * 7 + [bid]
                for bid, ids in done.items()]

    async def count(did, *_a):
        return ['x'] * total[did]

    async def posts():
        return [[k, v, ''] for k, v in saved.items()]

    async def upsert(k, v, _m):
        saved[k] = v
    monkeypatch.setattr(ld._db, 'get_all_bounties', bounties)
    monkeypatch.setattr(ld._db, 'get_all_index_posts', posts)
    monkeypatch.setattr(ld._db, 'upsert_index_post', upsert)
    monkeypatch.setattr(reg, 'get_bounty_completions_for_player', count)
    cog = ld.LadderCog(NS(get_guild=lambda _i: guild))

    def names(m):
        return [r.name for r in m.roles]

    async def go():
        await cog._sync()
        assert names(behind) == ['Insiders'] and len(said) == 1                     # told, not changed
        assert '**P4**: 5 bounties, should be Kingpin, has Insider' in said[0] and 'P2' not in said[0]
        done['8'] = [1, 2, 3, 9]
        total.update({'1': 1, '2': 2, '3': 1, '9': 1})
        new.fail = True
        with pytest.raises(RuntimeError):
            await cog._sync()
        assert names(vet)[-1] == 'Insiders' and names(new) == ['Loungers']           # others go ahead
        new.fail = False
        await cog._sync()
        await cog._sync()
        assert names(new) == ['Loungers', 'Regulars'] and names(vet) == ['Loungers', 'Regulars', 'Insiders']
        assert names(over) == ['Made Man']                                           # never lowered
        assert names(behind) == ['Insiders'] and len(said) == 3                      # one line each, once
        assert '**P2**' in said[1] and '**Insider**' in said[1] and '1 bounty' in said[2]
        done['9'] = [4]
        total['4'] = 6
        await cog._sync()
        assert names(behind) == ['Insiders', 'Legend']                               # catches up on the next one
        assert len(said) == 4 and '**Legend**' in said[3] and '6 bounties' in said[3]
    asyncio.run(go())
