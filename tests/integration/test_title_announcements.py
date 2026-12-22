"""A title handover is announced once per new holder, not on every tie wobble."""
import asyncio
from types import SimpleNamespace as NS

import pytest
import cogs.favourites as fav
from tests.integration.conftest import run

ROLE = NS(id=fav.CAMPAIGN_MASTER_ROLE_ID)


class Member:
    def __init__(self, id, name):
        self.id, self.nick, self.display_name, self.roles = id, None, name, []

    async def add_roles(self, r):
        self.roles.append(r)

    async def remove_roles(self, r):
        self.roles.remove(r)


@pytest.fixture
def lounge(monkeypatch):
    store, sent = {}, []

    async def get():
        return [[k, *v] for k, v in store.items()]

    async def put(k, a, b):
        store[k] = (a, b)

    async def send(msg, **kw):
        sent.append(msg)

    monkeypatch.setattr(fav._db, "get_all_index_posts", get)
    monkeypatch.setattr(fav._db, "upsert_index_post", put)
    dc, nil = Member(1, "DC"), Member(2, "Nildain")
    guild = NS(members=[dc, nil], get_channel=lambda _: NS(send=send),
               get_role=lambda i: ROLE if i == ROLE.id else None)

    def update(dc_boards, nil_boards):
        fav._TITLE_ANNOUNCE_LOCK = asyncio.Lock()
        pl = {"DC": [3] * dc_boards, "Nildain": [4] * nil_boards}
        top = min(pl, key=lambda p: (-len(pl[p]), sum(pl[p]) / len(pl[p])))
        run(fav.update_title_roles(guild, {"campaign_master": top, "_map_placements": pl},
                                   include_weekly=False))
    return NS(update=update, sent=sent, dc=dc, nil=nil)


def test_tie_wobble_announces_once(lounge):
    lounge.dc.roles.append(ROLE)
    for _ in range(4):
        lounge.update(21, 22)          # Nildain ahead on boards
        assert ROLE in lounge.nil.roles and ROLE not in lounge.dc.roles
        lounge.update(21, 21)          # tie: DC takes it on average, silently
        assert ROLE in lounge.dc.roles and ROLE not in lounge.nil.roles
    assert len(lounge.sent) == 1 and "**Nildain**, you are hereby" in lounge.sent[0]


def test_existing_holder_is_not_reannounced(lounge):
    lounge.nil.roles.append(ROLE)
    lounge.update(21, 22)              # first run after the deploy records Nildain
    lounge.update(21, 21)
    lounge.update(21, 22)
    assert lounge.sent == []


def test_real_change_of_leader_still_announced(lounge):
    lounge.dc.roles.append(ROLE)
    lounge.update(21, 22)
    lounge.update(23, 22)
    assert len(lounge.sent) == 2 and "**DC**, you are hereby" in lounge.sent[1]
