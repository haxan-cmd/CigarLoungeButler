"""A full map board with the year and all-time records still fits what Discord accepts."""
import asyncio

import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.leaderboards as lbs
import utils.db as db

RUN = 'https://discord.com/channels/1324379304544567356/1328832440927518920/15888457922763899%02d'


@pytest.mark.parametrize('name', ['NJ', 'Llama, Arbiter of Lethality X'])
def test_full_map_board_fits(monkeypatch, name):
    names = [f'{name}{i}' for i in range(10)]
    rows = [['Falmire - Agatha', n, str(i), str(230 - i), RUN % i, ''] for i, n in enumerate(names)]
    subs = []
    for i, n in enumerate(names):
        for j in range(6):
            s = [f'2027-01-02 00:00:0{j}', n, str(i), 'Messer', 'Raider', 'Falmire', 'Agatha', str(230 - i),
                 str(120 - i), '5', 'No', 'None', RUN % i] + [''] * 14
            s[20] = '12.5'
            subs.append(s)

    def gives(value):
        async def f(*_a):
            return value
        return f
    for fn, v in (('get_all_submissions', subs), ('get_board_submissions', subs), ('get_all_leaderboard_data', rows),
                  ('get_archived_board_rows', []), ('boards_started_at', '2027-01-01 05:10:00'),
                  ('get_all_players', [[str(i), n, '1328832440927518920'] for i, n in enumerate(names)]),
                  ('get_name_to_id_map', {n.lower(): str(i) for i, n in enumerate(names)})):
        monkeypatch.setattr(db, fn, gives(v))
    monkeypatch.setattr(lbs, '_get_lb_records', gives([]))
    monkeypatch.setenv('LAB_BASE_URL', 'https://thecigarlounge.app')
    entries = [{'player': r[1], 'did': r[2], 'score': int(r[3]), 'link': r[4]} for r in rows]
    (e,) = asyncio.run(lbs._rated_embeds('Falmire - Agatha', entries, True))
    assert len(e) <= 6000 and len(e.description) <= 4096 and all(len(f.value) <= 1024 for f in e.fields)
    assert e.description.startswith('**Takedowns \u00b7 2027**') and e.description.endswith(')')
    assert e.fields[-1].name == 'All-time records' and 'Full all-time board' in e.fields[-1].value
