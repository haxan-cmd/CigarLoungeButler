"""
utils/profile.py — pure aggregation for the web player profile (/lab/profile).

Everything here works on legacy submission rows (lists of strings, see CLAUDE.md
"Row shapes") plus a utils.aggregates.Identity, so a player's IGN variants
collapse to one canonical key exactly like the rankings do. No DB, no discord:
the async orchestration lives in cogs.registry.build_profile_payload.

Exclusions follow the rest of the bot: Resubmit / Unlisted rows are left out of
averages, records, form, activity and chivgamis (see aggregates._excluded).
VIP runs count toward totals, records and run counts, but not toward any average or lounge
rank: the extra kills inflate them (the boards' ratings leave VIP out for the same reason).
"""
import math
from collections import defaultdict
from datetime import date, timedelta

from utils.parsing import is_vip
from utils.tilt import orientation

_TS, _NAME, _DID, _WEAPON, _SUB, _MAP, _FACTION = 0, 1, 2, 3, 4, 5, 6
_TD, _K, _D, _VIP, _FEATS, _LINK = 7, 8, 9, 10, 11, 12
_KS, _TEAM_NEXT, _SCORE = 20, 22, 24     # _TEAM_NEXT: best teammate's takedowns

def name_links(players, name_to_id, *row_sets):
    """{lowercased name: registry name} for every registry name plus every name used in the
    given run/board rows (name at 1, id at 2). Boards keep the name a run was posted under,
    so an old name has to lead to the profile the player has now. Names with no registered
    player behind them are left out: they have no profile to open."""
    by_id, out = {}, {}
    for p in players:
        did, nm = _s(p[0]), _s(p[1]) if len(p) > 1 else ''
        if nm:
            out.setdefault(nm.lower(), nm)
            if did:
                by_id[did] = nm
    for rows in row_sets:
        for r in rows:
            nm = _s(r[1]).lower() if len(r) > 2 else ''
            if nm and nm not in out:
                real = by_id.get(_s(r[2]) or name_to_id.get(nm, ''))
                if real:
                    out[nm] = real
    return out


_TILT_TAGS = ('Uphill', 'Outmatched', 'Brutal')


def _s(x):
    return str(x).strip() if x is not None else ''


def _i(x):
    try:
        return int(float(_s(x)))
    except (ValueError, TypeError):
        return None


def _f(x):
    try:
        return float(_s(x))
    except (ValueError, TypeError):
        return None


def _col(row, i):
    return row[i] if len(row) > i else None


def excluded(row):
    """Resubmitted or mod-unlisted run (matches aggregates._excluded)."""
    feats = _s(_col(row, _FEATS)).lower()
    return 'unlisted' in feats or 'resubmit' in feats


def _vip(row):
    return is_vip(_s(_col(row, _VIP)))


def _key(row, identity):
    return identity.resolve(_s(_col(row, _NAME)), _s(_col(row, _DID)))[0]


def own_rows(subs, key, identity):
    """The player's listed runs, oldest first (sorted by timestamp text)."""
    out = [r for r in subs
           if len(r) > _D and not excluded(r) and _key(r, identity) == key]
    out.sort(key=lambda r: _s(r[_TS]))
    return out


# ── career averages + lounge percentiles ─────────────────────────────────────

_STATS = ('avg_td', 'avg_kills', 'kd', 'kill_share', 'warlord', 'lethality', 'avg_score', 'team_top')
# Runs needed to be ranked. Someone who only posts a few huge games would otherwise sit above
# people who post everything. web/lab.html's RK_MIN is the same number.
RANK_MIN_RUNS = 20
# Not every run has these, so a rank needs this many runs that do: stat -> its run count.
_SPARSE = {'avg_score': 'score_runs', 'team_top': 'team_runs'}


class _Acc:
    __slots__ = ('games', 'td', 'k', 'd', 'ks', 'ks_n', 'wl', 'wl_n', 'ltd', 'lk',
                 'sc', 'sc_n', 'top', 'top_n', 'all_td', 'all_k')

    def __init__(self):
        self.all_td = self.all_k = 0
        self.sc = self.sc_n = self.top = self.top_n = 0
        self.games = self.td = self.k = self.d = 0
        self.ks = self.wl = 0.0
        self.ks_n = self.wl_n = 0
        self.ltd = self.lk = 0

    def add(self, row):
        td, k, d = _i(_col(row, _TD)), _i(_col(row, _K)), _i(_col(row, _D))
        if td is None or k is None:
            return
        self.all_td += td
        self.all_k += k
        if _vip(row):
            return
        self.games += 1
        self.td += td
        self.k += k
        self.d += (d or 0)
        if td > 0 and k > 0:
            self.ltd += td
            self.lk += k
        ks = _f(_col(row, _KS))
        if ks and 0 < ks <= 100:
            self.ks += ks
            self.ks_n += 1
            if k > 0 and td > 0:
                self.wl += td * ks / k
                self.wl_n += 1
        score = _i(_col(row, _SCORE))
        if score and score > 0:
            self.sc += score
            self.sc_n += 1
        mate = _i(_col(row, _TEAM_NEXT))
        if mate is not None:
            self.top += td > mate
            self.top_n += 1

    def result(self):
        g = self.games
        if not g:
            return {s: None for s in _STATS} | {'games': 0, 'total_td': self.all_td,
                                                'total_kills': self.all_k}
        return {
            'games': g,
            'avg_td': round(self.td / g, 1),
            'avg_kills': round(self.k / g, 1),
            'avg_deaths': round(self.d / g, 1),
            'kd': round(self.k / max(self.d, 1), 2),
            'kill_share': round(self.ks / self.ks_n, 1) if self.ks_n else None,
            'warlord': round(self.wl / self.wl_n, 1) if self.wl_n else None,
            'lethality': round(self.lk / self.ltd * 100, 1) if self.ltd else None,
            'total_td': self.all_td,
            'total_kills': self.all_k,
            'avg_score': round(self.sc / self.sc_n) if self.sc_n else None,
            'score_runs': self.sc_n,
            # % of games with the most takedowns on their own side
            'team_top': round(self.top / self.top_n * 100, 1) if self.top_n else None,
            'team_topped': self.top,
            'team_runs': self.top_n,
        }


def career_stats(rows):
    """Averages over a player's listed non-VIP runs (`games`), and totals over all of them."""
    acc = _Acc()
    for r in rows:
        acc.add(r)
    return acc.result()


def lounge_results(subs, identity):
    """{player key: career stats} for the whole lounge. The same for every profile, so
    callers can compute it once and hand it to lounge_percentiles."""
    accs = defaultdict(_Acc)
    for r in subs:
        if len(r) > _D and not excluded(r):
            accs[_key(r, identity)].add(r)
    return {k: a.result() for k, a in accs.items()}


def lounge_weapon_totals(subs):
    """{weapon: (takedowns, runs)} over every listed non-VIP run, for weapon_usage's comparison."""
    out = defaultdict(lambda: [0, 0])
    for r in subs:
        td = _i(_col(r, _TD))
        if td is None or _i(_col(r, _K)) is None or len(r) <= _D or excluded(r) or _vip(r):
            continue
        t = out[_s(_col(r, _WEAPON))]
        t[0] += td
        t[1] += 1
    return {w: tuple(t) for w, t in out.items()}


def lounge_percentiles(subs, key, identity, min_games=RANK_MIN_RUNS, results=None):
    """For each career stat: {value, rank, of, top_pct} against every player with
    at least `min_games` listed runs. top_pct is the 'top X%' figure (1 = best).
    A stat is None when the player is under min_games or has no value for it.
    Pass a precomputed lounge_results() as `results` to skip the full scan."""
    if results is None:
        results = lounge_results(subs, identity)
    pool = {k: v for k, v in results.items() if v['games'] >= min_games}
    mine = results.get(key)
    out = {}
    for stat in _STATS:
        val = mine.get(stat) if mine else None
        need = _SPARSE.get(stat, 'games')
        if val is None or key not in pool or mine[need] < min_games:
            out[stat] = None
            continue
        vals = [v[stat] for v in pool.values()
                if v[stat] is not None and v[need] >= min_games]
        better = sum(1 for v in vals if v > val)
        rank = better + 1
        n = len(vals)
        out[stat] = {'value': val, 'rank': rank, 'of': n,
                     'top_pct': max(1, math.ceil(rank / n * 100)) if n else None}
    return out


# ── per-weapon usage, map records ────────────────────────────────────────────

def weapon_usage(rows, lounge=None, min_runs=5, min_others=10):
    """[{weapon, runs, avg_td, avg_kills, best_td, vs_lounge}] by runs desc.
    vs_lounge: avg takedowns minus everyone ELSE's average on that weapon, given
    lounge_weapon_totals(). None on a thin sample from either side."""
    by = defaultdict(list)
    for r in rows:
        w = _s(_col(r, _WEAPON))
        if w:
            by[w].append(r)
    out = []
    for w, rs in by.items():
        st = career_stats(rs)
        tds = [_i(r[_TD]) for r in rs if _i(r[_TD]) is not None]
        vs = None
        if lounge and st['games'] >= min_runs:
            my_td, my_n = lounge_weapon_totals(rs)[w]
            others_td, others_n = (a - b for a, b in zip(lounge.get(w, (0, 0)), (my_td, my_n)))
            if others_n >= min_others:
                vs = round(my_td / my_n - others_td / others_n, 1)
        out.append({'weapon': w, 'runs': len(rs), 'avg_td': st['avg_td'], 'vs_lounge': vs,
                    'avg_kills': st['avg_kills'], 'best_td': max(tds) if tds else None})
    out.sort(key=lambda x: (-x['runs'], x['weapon']))
    return out


def _map_key(row):
    m = _s(_col(row, _MAP))
    return (m, _s(_col(row, _FACTION))) if m and m.lower() != 'none' else None


def lounge_map_totals(subs):
    """{(map, faction): (runs, takedowns, kills)} over every listed non-VIP run, for map_usage."""
    out = defaultdict(lambda: [0, 0, 0])
    for r in subs:
        td, k, key = _i(_col(r, _TD)), _i(_col(r, _K)), _map_key(r)
        if td is None or k is None or not key or len(r) <= _D or excluded(r) or _vip(r):
            continue
        for i, v in enumerate((1, td, k)):
            out[key][i] += v
    return {key: tuple(t) for key, t in out.items()}


def map_usage(rows, lounge=None, min_runs=5, min_others=10):
    """[{map, runs, avg_td, avg_kills, vs_td, vs_kills, sides}], most played first. `sides`
    holds the same numbers per faction, plus which side it plays ('Attack'/'Defense'/None).
    vs_*: the average minus everyone ELSE's on that map (or map + faction), given
    lounge_map_totals(). None on a thin sample from either side, as in weapon_usage."""
    mine, everyone, played = defaultdict(dict), defaultdict(dict), defaultdict(int)
    for r in rows:
        key = _map_key(r)
        if key:
            played[key] += 1
            mine[key[0]][key[1]] = (0, 0, 0)
    for (m, f), t in lounge_map_totals(rows).items():
        mine[m][f] = t
    for (m, f), t in (lounge or {}).items():
        everyone[m][f] = t

    def stats(own, total, runs):
        n, td, k = own
        o_n, o_td, o_k = (a - b for a, b in zip(total, own))
        fair = n >= min_runs and o_n >= min_others
        return {'runs': runs, 'avg_td': round(td / n, 1) if n else None,
                'avg_kills': round(k / n, 1) if n else None,
                'vs_td': round(td / n - o_td / o_n, 1) if fair else None,
                'vs_kills': round(k / n - o_k / o_n, 1) if fair else None}

    def add(ts):
        return tuple(map(sum, zip(*ts))) or (0, 0, 0)

    out = []
    for m, by in mine.items():
        sides = [{'faction': f, 'side': orientation(m, f), **stats(t, everyone[m].get(f, (0, 0, 0)), played[m, f])}
                 for f, t in by.items()]
        sides.sort(key=lambda x: (-x['runs'], x['faction']))
        out.append({'map': m, **stats(add(by.values()), add(everyone[m].values()),
                                       sum(played[m, f] for f in by)), 'sides': sides})
    return sorted(out, key=lambda x: (-x['runs'], x['map']))


def best_score(rows):
    """{value, link} of the highest scoreboard score, or None."""
    top = max(rows, key=lambda r: _i(_col(r, _SCORE)) or 0, default=None)
    value = _i(_col(top, _SCORE)) if top else None
    return {'value': value, 'link': _s(_col(top, _LINK))} if value and value > 0 else None


def side_split(rows, min_runs=5):
    """{'Attack': career stats, 'Defense': career stats}, or None unless both sides have
    min_runs. The same formulas as the headline numbers, so they can be compared."""
    by = {'Attack': [], 'Defense': []}
    for r in rows:
        side = orientation(_s(_col(r, _MAP)), _s(_col(r, _FACTION)))
        if side:
            by[side].append(r)
    out = {side: career_stats(rs) for side, rs in by.items()}
    return out if all(s['games'] >= min_runs for s in out.values()) else None


def map_records(rows):
    """[{map, faction, runs, best_td, best_td_link, best_kills, best_kills_link}]
    per map + faction (the map board key), most-played first."""
    by = {}
    for r in rows:
        m = _s(_col(r, _MAP))
        if not m or m.lower() == 'none':
            continue
        f = _s(_col(r, _FACTION))
        e = by.setdefault((m, f), {'map': m, 'faction': f, 'runs': 0,
                                   'best_td': 0, 'best_td_link': '',
                                   'best_kills': 0, 'best_kills_link': ''})
        e['runs'] += 1
        td, k = _i(r[_TD]) or 0, _i(r[_K]) or 0
        lk = _s(_col(r, _LINK))
        if td > e['best_td']:
            e['best_td'], e['best_td_link'] = td, lk
        if k > e['best_kills']:
            e['best_kills'], e['best_kills_link'] = k, lk
    return sorted(by.values(), key=lambda e: (-e['runs'], e['map'], e['faction']))


# ── recent form + activity ───────────────────────────────────────────────────

def _tilt(row):
    feats = [x.strip() for x in _s(_col(row, _FEATS)).split(',')]
    for t in reversed(_TILT_TAGS):
        if t in feats:
            return t
    return ''


def recent_form(rows, n=15):
    """Last n listed runs, newest first: {ts, weapon, subclass, map, faction, td,
    k, d, kill_share, score, tilt, vip, link}."""
    out = []
    for r in reversed(rows[-n:] if n else rows):
        ks = _f(_col(r, _KS))
        out.append({
            'ts': _s(r[_TS])[:19],
            'weapon': _s(_col(r, _WEAPON)), 'subclass': _s(_col(r, _SUB)),
            'map': _s(_col(r, _MAP)), 'faction': _s(_col(r, _FACTION)),
            'td': _i(r[_TD]), 'k': _i(r[_K]), 'd': _i(r[_D]),
            'kill_share': round(ks, 1) if ks and 0 < ks <= 100 else None,
            'score': _i(_col(r, _SCORE)),
            'tilt': _tilt(r),
            'vip': _s(_col(r, _VIP)).lower() == 'yes',
            'link': _s(_col(r, _LINK)),
        })
    return out


def _day(ts):
    t = _s(ts)[:10]
    try:
        return date.fromisoformat(t)
    except ValueError:
        return None


def activity(rows):
    """{days: {'YYYY-MM-DD': runs}, active_days, first, last, longest_streak}.
    longest_streak = most consecutive calendar days with at least one run."""
    days = defaultdict(int)
    for r in rows:
        d = _day(r[_TS])
        if d:
            days[d] += 1
    if not days:
        return {'days': {}, 'active_days': 0, 'first': None, 'last': None,
                'longest_streak': 0}
    ordered = sorted(days)
    best = cur = 1
    for a, b in zip(ordered, ordered[1:]):
        cur = cur + 1 if b - a == timedelta(days=1) else 1
        best = max(best, cur)
    return {'days': {d.isoformat(): c for d, c in sorted(days.items())},
            'active_days': len(days), 'first': ordered[0].isoformat(),
            'last': ordered[-1].isoformat(), 'longest_streak': best}


# ── chivgamis ────────────────────────────────────────────────────────────────

def first_statlines(subs):
    """{(td, k, d): row} for the first listed occurrence of every statline."""
    first = {}
    for r in sorted((r for r in subs if len(r) > _D and not excluded(r)),
                    key=lambda r: _s(r[_TS])):
        td, k, d = _i(r[_TD]), _i(r[_K]), _i(r[_D])
        if td is None or k is None or d is None:
            continue
        line = (td, k, d)
        if line not in first:
            first[line] = r
    return first


def player_chivgamis(subs, key, identity, first=None):
    """Statlines (TD/K/D) this player MINTED: the first listed occurrence of that
    exact line anywhere in the lounge was theirs. Oldest first:
    [{td, k, d, ts, link}]. Mirrors db.chivgamis_since's first-occurrence rule.
    Pass a precomputed first_statlines() as `first` to skip the full scan."""
    if first is None:
        first = first_statlines(subs)
    out = [{'td': ln[0], 'k': ln[1], 'd': ln[2], 'ts': _s(r[_TS])[:19],
            'link': _s(_col(r, _LINK))}
           for ln, r in first.items() if _key(r, identity) == key]
    out.sort(key=lambda x: x['ts'])
    return out
