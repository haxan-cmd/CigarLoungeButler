"""The Gazette end to end: runs + chat in, one picture out, once a day."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")
pytest.importorskip("matplotlib")

import cogs.bounty as bounty
import cogs.personality as per

NOW = datetime.now(timezone.utc)


def test_posts_once_and_survives_a_broken_summary(monkeypatch):
    sent, posts, asked = [], [], []

    def msg(i, bot=False, files=()):
        text = f'I think <the> maul is overrated {i}'
        return NS(author=NS(bot=bot, id=99 if bot else i, display_name=f'P{i % 4}'), content=text, clean_content=text,
                  created_at=NOW - timedelta(minutes=i + 1), reactions=[NS(count=2)], attachments=list(files))

    class Ch:
        def history(self, **kw):
            async def gen():
                for i in range(30):
                    yield msg(i)
                yield msg(31, True, [NS(filename='cigar_gazette.png')])
            return gen()

        async def send(self, content=None, **kw):
            import json
            view = kw.get('view')
            sent.append((json.dumps(view.to_components(), ensure_ascii=False) if view else content, kw))
    guild = NS(get_channel=lambda _i: Ch(), me=NS(id=99))
    run = [''] * 27
    run[1], run[2], run[3], run[5], run[6], run[7], run[8], run[9], run[11] = 'DC', '1', 'Maul', 'Falmire', 'Agatha', '150', '104', '9', '100 Kills'
    run[12] = 'L1'

    async def recent(_m):
        return [run]

    async def none(*_a):
        return []

    async def stored():
        return [['Maul', 'DC', '1', '150', 'L1', 'Maul'], ['Messer', 'Old', '2', '170', 'L0', 'Messer']]

    async def index():
        return posts

    async def upsert(name, a, b):
        posts[:] = [[name, a, b]]

    async def ai(system, prompt, *_a, **_k):
        asked.append(prompt)
        return ('{"items":[{"headline":"Maul on trial","body":"P1 thinks it is overrated.","people":["P1"]}],"quote":null}'
                if len(asked) == 1 else 'sorry, no')
    monkeypatch.setattr(per._db, 'get_recent_submissions', recent)
    monkeypatch.setattr(per._db, 'chivgamis_since', none)
    monkeypatch.setattr(per._db, 'get_all_leaderboard_data', stored)
    monkeypatch.setattr(per._db, 'get_board_submissions', lambda: recent(0))
    monkeypatch.setattr(per._db, 'get_all_index_posts', index)
    monkeypatch.setattr(per._db, 'upsert_index_post', upsert)
    monkeypatch.setattr(per, '_butler_complete', ai)
    evening = datetime(2026, 12, 27, 20, 40, tzinfo=timezone.utc)
    monkeypatch.setattr(bounty, '_community_now', lambda: evening)
    cog = NS(bot=NS(get_guild=lambda _i: guild))
    cog._gazette_talk = lambda g, s: per.PersonalityCog._gazette_talk(cog, g, s)
    cog._gazette_firsts = lambda r: per.PersonalityCog._gazette_firsts(cog, r)
    cog._run_run_of_the_day = lambda **k: per.PersonalityCog._run_run_of_the_day(cog, **k)

    async def go():
        tick = per.PersonalityCog.run_of_the_day.coro
        posts[:] = [['job:gazette', str(int((evening - timedelta(days=1)).timestamp())), '']]
        await tick(cog)
        assert len(sent) == 1 and '104 kills' in sent[0][0] and 'Maul on trial' in sent[0][0]
        assert [f.filename for f in sent[0][1]['files']] == ['gazette_1.png', 'gazette_2.png', 'gazette_3.png']
        assert 'DC takes 2 number ones: Maul 150 TD' in sent[0][0] and 'Falmire/Agatha 104 K' in sent[0][0] and 'Old' not in sent[0][0]
        assert all(f'attachment://{f.filename}' in sent[0][0] for f in sent[0][1]['files']) and 'P1: I think' in asked[0]
        posts[:] = [['job:gazette', str(int(evening.timestamp())), '']]
        await tick(cog)
        assert len(sent) == 1                       # already out today
        await cog._run_run_of_the_day(force=True)   # the AI answers nonsense: still a page
        assert len(sent) == 2 and 'Maul on trial' not in sent[1][0]
        said = []

        async def note(text, **_k):
            said.append(text)

        async def defer(**_k):
            pass
        monkeypatch.setattr('utils.helpers.is_mod', lambda _i: True)
        it = NS(response=NS(defer=defer), followup=NS(send=note))
        before = list(posts)
        await per.PersonalityCog.gazette_now.callback(cog, it)
        assert said[-1] == 'Gazette posted in the nerve centre.' and posts == before
        await per.PersonalityCog.gazette_now.callback(cog, it, 'main')
        assert said[-1] == 'Gazette posted in main.' and posts != before and len(sent) == 4
    asyncio.run(go())
