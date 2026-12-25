"""The website's VIP switch on the weapon and map boards."""
import pytest

pytest.importorskip("discord")
pytest.importorskip("asyncpg")

import cogs.leaderboards as lb


def sub(name, did, td, k, vip, link, feats='None'):
    r = [''] * 27
    r[1], r[2], r[3], r[5], r[6], r[7], r[8] = name, did, 'Messer', 'Falmire', 'Agatha', str(td), str(k)
    r[10], r[11], r[12] = 'Yes' if vip else 'No', feats, link
    return r


def test_best_runs_keep_vip_apart_and_merge_to_one_row_each():
    subs = [sub('A', '1', 120, 50, False, 'a'), sub('A', '1', 200, 90, True, 'av'),
            sub('B', '2', 150, 60, False, 'b'), sub('B', '2', 140, 95, True, 'bv'),
            sub('C', '3', 300, 200, True, 'c', 'Unlisted')]
    runs = lb._best_runs(subs, {'2': 'Bee'})
    for board in ('Messer', 'Falmire - Agatha'):
        vip, plain = runs[board][True], runs[board][False]
        assert {k: e['score'] for k, e in vip['td'].items()} == {'1': 200, '2': 140}   # C is hidden
        both = lb._top_entries(plain['td'].values(), vip['td'].values())
        assert [(e['name'], e['score'], e['vip']) for e in both] == [('A', 200, True), ('Bee', 150, False)]
        kills = lb._top_entries(plain['kills'].values(), vip['kills'].values())
        assert [(e['name'], e['score']) for e in kills] == [('Bee', 95), ('A', 90)]
