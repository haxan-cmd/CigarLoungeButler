"""The season board must be ONE post: edited in place, never duplicated."""
import asyncio
from types import SimpleNamespace as NS

import cogs.favourites as fav
from tests.integration.conftest import run

ME = "bot"
TITLE = "📋  Butler Monthly   January — season so far"


class Msg:
    def __init__(self, ch, id, title=TITLE, author=ME, pinned=False):
        self.ch, self.id, self.author, self.pinned = ch, id, author, pinned
        self.embeds = [NS(title=title)]
        self.edits = 0

    async def edit(self, embed=None, **kw):
        self.embeds, self.edits = [embed], self.edits + 1

    async def delete(self):
        self.ch.msgs.remove(self)

    async def pin(self, reason=None):
        self.pinned = True


class Channel:
    def __init__(self, fail=False):
        self.msgs, self.fail = [], fail

    async def pins(self):
        await asyncio.sleep(0)
        for m in [m for m in self.msgs if m.pinned]:
            yield m

    async def history(self, limit=100):
        await asyncio.sleep(0)
        if self.fail:
            raise RuntimeError("discord 503")
        for m in self.msgs[::-1][:limit]:
            yield m

    async def send(self, embed=None, **kw):
        await asyncio.sleep(0)
        m = Msg(self, 1000 + len(self.msgs), embed.title)
        self.msgs.append(m)
        return m


def refresh(ch, times=1, title=TITLE):
    fav._FAV_BOARD_LOCK = asyncio.Lock()
    guild = NS(me=ME, get_channel=lambda _id: ch)

    async def go():
        await asyncio.gather(*(fav.refresh_favourites_message(guild, NS(title=title))
                               for _ in range(times)))
    run(go())


def test_concurrent_refreshes_post_one_board():
    ch = Channel()
    refresh(ch, times=6)
    assert len(ch.msgs) == 1 and ch.msgs[0].pinned


def test_failed_lookup_never_posts():
    ch = Channel(fail=True)
    refresh(ch)
    assert ch.msgs == []


def test_pinned_board_found_behind_many_messages():
    ch = Channel()
    ch.msgs = [Msg(ch, 1, pinned=True)] + [Msg(ch, i, "chat", "x") for i in range(2, 90)]
    refresh(ch)
    assert len(ch.msgs) == 89 and ch.msgs[0].edits == 1


def test_duplicate_removed_original_and_others_kept():
    ch = Channel()
    guide = Msg(ch, 1, "Butler Monthly — Title Guide")
    orig, dup = Msg(ch, 2, "📋  Butler Monthly   December — season so far", pinned=True), Msg(ch, 3)
    human = Msg(ch, 4, author="someone")
    old = Msg(ch, 5, "📋  Butler Monthly   November — season so far")
    ch.msgs = [guide, orig, dup, human, old]
    refresh(ch)
    assert ch.msgs == [guide, orig, human, old]
    assert orig.edits == 1 and guide.edits == 0
