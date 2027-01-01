"""The group card end to end: start, replies, a restart, a deleted reply, finish."""
import asyncio
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")
pytest.importorskip("matplotlib")

import cogs.card as cc


def test_card_from_start_to_finish(monkeypatch):
    sent, edits, said, reacts, store = [], [], [], [], {}

    class Ch:
        id = 5

        async def send(self, text, **kw):
            sent.append((text, kw))
            return NS(id=100 + len(sent))

        def get_partial_message(self, mid):
            async def edit(**kw):
                edits.append(mid)
            return NS(edit=edit)
    ch = Ch()

    async def ready():
        pass
    bot = NS(get_channel=lambda _i: ch, wait_until_ready=ready)

    async def upsert(name, text, b):
        store[name] = text

    async def index():
        return [[k, v, ''] for k, v in store.items()]
    monkeypatch.setattr(cc._db, 'upsert_index_post', upsert)
    monkeypatch.setattr(cc._db, 'get_all_index_posts', index)
    monkeypatch.setattr(cc, 'is_mod', lambda _i: True)
    monkeypatch.setattr(cc, '_REDRAW', 0)
    monkeypatch.setattr(cc, '_REPOST', 3)

    async def note(text, **_k):
        said.append(text)

    async def defer(**_k):
        pass
    it = NS(response=NS(defer=defer, send_message=note), followup=NS(send=note), channel=ch, channel_id=5)

    def msg(mid, uid, text, to=101, bot_=False):
        async def react(e):
            reacts.append((mid, e))
        return NS(id=mid, author=NS(id=uid, bot=bot_, display_name=f'P{uid}'), clean_content=text,
                  reference=NS(message_id=to) if to else None, add_reaction=react)

    async def go():
        cog = cc.CardCog(bot)
        await cc.CardCog.start.callback(cog, it, 'DC')
        assert 'next few words (5 at most)' in sent[0][0]
        await cc.CardCog.start.callback(cog, it, 'X')
        assert 'already a card open' in said[-1]
        await cog.on_message(msg(1, 1, 'may your maul'))
        await cog.on_message(msg(2, 2, 'never', to=None))     # ordinary chat
        await cog.on_message(msg(3, 3, 'bot words', bot_=True))
        await cog._drawing
        assert edits == [101] and [r[0] for r in reacts] == [1]

        cog = cc.CardCog(bot)                                  # the bot restarts
        await cog._load()
        await cog.on_message(msg(4, 2, 'stop swinging'))
        await cog.on_message(msg(5, 3, 'at ladders'))
        await cog.on_message(msg(6, 4, 'rude bit'))
        await cog._drawing
        assert len(sent) == 2 and cog.card['msgs'] == [101, 102]   # posted again further down
        await cog.on_raw_message_delete(NS(message_id=6))
        await cog._drawing
        assert cog.is_reply(msg(7, 9, 'x', to=101)) and cog.is_reply(msg(7, 9, 'x', to=102))
        await cc.CardCog.finish.callback(cog, it, NS(mention='<@77>', id=77))
        assert '<@77>' in sent[-1][0] and 'may your maul stop swinging at ladders' in sent[-1][1]['file'].description
        assert 'rude' not in sent[-1][1]['file'].description
        assert cog.card is None and store['group_card'] == '' and not cog.is_reply(msg(8, 1, 'late'))
        await cc.CardCog.finish.callback(cog, it)
        assert said[-1] == "There's no card open." and 'butler_card' not in store

        # One written to him: he keeps it, shows it when asked, and brings it up when it's time.
        await cc.CardCog.start.callback(cog, it, 'Butler')
        assert 'writing me a card' in sent[-1][0] and 'Reply to this message' in sent[-1][0]
        await cog.on_message(msg(20, 1, 'never change', to=cog.card['msgs'][0]))
        await cc.CardCog.finish.callback(cog, it)
        assert 'keeping it' in sent[-1][0] and 'keeps this one' in said[-1]
        cog = cc.CardCog(bot)
        await cog._load()
        replies = []

        async def reply(text, **kw):
            replies.append(kw['file'].description)
        ask = NS(content='butler show us your card', reply=reply)
        assert not await cog.show_if_asked(ask, False) and await cog.show_if_asked(ask, True)
        assert replies == ['Dear Butler, never change']
        assert not await cog.show_if_asked(ask, True)          # not twice in a minute
        monkeypatch.setattr('cogs.bounty._community_now', lambda: NS(hour=15))
        n = len(sent)
        await cc.CardCog.reminisce.coro(cog)
        assert len(sent) == n                                  # too soon
        cog.kept['next'] = 0
        await cc.CardCog.reminisce.coro(cog)
        await cc.CardCog.reminisce.coro(cog)
        assert len(sent) == n + 1 and 'never change' in sent[-1][1]['file'].description
    asyncio.run(go())
