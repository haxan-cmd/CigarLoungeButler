"""
utils/ranged.py: who shoots things. Pure and unit-tested.

Under 1% of the lounge's runs use a ranged weapon, so: the Ranged Enjoyer role for a few of
them (kept once earned), the Ranged Connoisseur role for whoever has the most, and a purist
rating (the share of a player's runs that are ranged) on the website profile. Roles are
handed out by cogs/ranged.py. Resubmitted and unlisted runs don't count; VIP runs do.
"""
from utils.boards import archer_weapons
from utils.profile import _i, _key, _s, excluded

ENJOYER_RUNS = 3
PURIST_RUNS = 5


def standings(subs, identity):
    """[{key, name, ranged, runs, share, avg_td}] for everyone with a ranged run: most ranged
    runs first, better average takedowns on them breaking ties."""
    weapons, by = archer_weapons(), {}
    for r in subs:
        if len(r) < 9 or excluded(r):
            continue
        k = _key(r, identity)
        e = by.setdefault(k, {'key': k, 'name': identity.resolve(_s(r[1]), _s(r[2]))[1], 'ranged': 0, 'runs': 0, 'td': 0})
        e['runs'] += 1
        if _s(r[3]) in weapons:
            e['ranged'] += 1
            e['td'] += _i(r[7]) or 0
    out = [e for e in by.values() if e['ranged']]
    for e in out:
        e['share'] = round(e['ranged'] / e['runs'] * 100, 1)
        e['avg_td'] = e.pop('td') / e['ranged']
    return sorted(out, key=lambda e: (-e['ranged'], -e['avg_td'], e['name'].lower()))


def enjoyers(table):
    return [e for e in table if e['ranged'] >= ENJOYER_RUNS]


def connoisseur(table):
    """Whoever leads, once they've earned the lower role."""
    return table[0] if enjoyers(table[:1]) else None


def profile(table, key):
    """{ranged, title, purist: {share, rank, of} | None} for one player's page."""
    me = next((e for e in table if e['key'] == key), None)
    if not me:
        return {'ranged': 0, 'title': '', 'purist': None}
    pool = [e['share'] for e in table if e['ranged'] >= PURIST_RUNS]
    return {'ranged': me['ranged'],
            'title': 'Ranged Connoisseur' if connoisseur(table) is me
            else 'Ranged Enjoyer' if me['ranged'] >= ENJOYER_RUNS else '',
            'purist': {'share': me['share'], 'rank': 1 + sum(s > me['share'] for s in pool), 'of': len(pool)}
            if me['ranged'] >= PURIST_RUNS else None}
