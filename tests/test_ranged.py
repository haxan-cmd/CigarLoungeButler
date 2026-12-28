"""Ranged Enjoyer / Connoisseur and the purist rating."""
from utils import ranged as R
from utils.aggregates import Identity

IDENT = Identity([['1', 'Syl'], ['2', 'Cuz'], ['3', 'Foo'], ['4', 'Bald']], {})


def runs(did, weapon, n, td=100, feats=''):
    r = [''] * 27
    r[1], r[2], r[3], r[7], r[8], r[11] = 'x' + did, did, weapon, str(td), '40', feats
    return [list(r) for _ in range(n)]


SUBS = (runs('1', 'Bow', 5, 134) + runs('2', 'Throwing Axe', 5, 115) + runs('2', 'Messer', 5)
        + runs('3', 'Javelin', 2) + runs('3', 'Bow', 4, feats='Resubmit') + runs('4', 'Maul', 30))


def test_roles_and_tie_break():
    t = R.standings(SUBS, IDENT)
    assert [(e['name'], e['ranged'], e['share']) for e in t] == [('Syl', 5, 100), ('Cuz', 5, 50), ('Foo', 2, 100)]
    assert [e['name'] for e in R.enjoyers(t)] == ['Syl', 'Cuz'] and R.connoisseur(t)['name'] == 'Syl'
    assert R.connoisseur(R.standings(runs('3', 'Javelin', 2), IDENT)) is None and R.connoisseur([]) is None


def test_profile():
    t = R.standings(SUBS, IDENT)
    assert R.profile(t, '1') == {'ranged': 5, 'title': 'Ranged Connoisseur', 'purist': {'share': 100, 'rank': 1, 'of': 2}}
    assert R.profile(t, '2')['title'] == 'Ranged Enjoyer' and R.profile(t, '2')['purist']['rank'] == 2
    assert R.profile(t, '3') == {'ranged': 2, 'title': '', 'purist': None}      # 2 runs isn't a purist
    assert R.profile(t, '4')['ranged'] == 0
