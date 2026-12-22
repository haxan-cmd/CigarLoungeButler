"""
utils/profile.py — pure aggregation for the web player profile (/lab/profile).

Everything here works on legacy submission rows (lists of strings, see CLAUDE.md
"Row shapes") plus a utils.aggregates.Identity, so a player's IGN variants
collapse to one canonical key exactly like the rankings do. No DB, no discord:
the async orchestration lives in cogs.registry.build_profile_payload.

Exclusions follow the rest of the bot: Resubmit / Unlisted rows are left out of
averages, records, form, activity and chivgamis (see aggregates._excluded).
"""
import math
from collections import defaultdict
from datetime import date, timedelta

_TS, _NAME, _DID, _WEAPON, _SUB, _MAP, _FACTION = 0, 1, 2, 3, 4, 5, 6
_TD, _K, _D, _VIP, _FEATS, _LINK = 7, 8, 9, 10, 11, 12
_KS, _SCORE = 20, 24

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


def _key(row, identity):
    return identity.resolve(_s(_col(row, _NAME)), _s(_col(row, _DID)))[0]


def own_rows(subs, key, identity):
    """The player's listed runs, oldest first (sorted by timestamp text)."""
    out = [r for r in subs
           if len(r) > _D and not excluded(r) and _key(r, identity) == key]
    out.sort(key=lambda r: _s(r[_TS]))
    return out


# ── career averages + lounge percentiles ─────────────────────────────────────

_STATS = ('avg_td', 'avg_kills', 'kd', 'kill_share', 'warlord', 'lethality')


class _Acc:
    __slots__ = ('games', 'td', 'k', 'd', 'ks', 'ks_n', 'wl', 'wl_n', 'ltd', 'lk')

    def __init__(self):
        self.games = self.td = self.k = self.d = 0
        self.ks = self.wl = 0.0
        self.ks_n = self.wl_n = 0
        self.ltd = self.lk = 0

    def add(self, row):
        td, k, d = _i(_col(row, _TD)), _i(_col(row, _K)), _i(_col(row, _D))
        if td is None or k is None:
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

    def result(self):
        g = self.games
        if not g:
            return {s: None for s in _STATS} | {'games': 0}
        return {
            'games': g,
            'avg_td': round(self.td / g, 1),
            'avg_kills': round(self.k / g, 1),
            'avg_deaths': round(self.d / g, 1),
            'kd': round(self.k / max(self.d, 1), 2),
            'kill_share': round(self.ks / self.ks_n, 1) if self.ks_n else None,
            'warlord': round(self.wl / self.wl_n, 1) if self.wl_n else None,
            'lethality': round(self.lk / self.ltd * 100, 1) if self.ltd else None,
        }


def career_stats(rows):
    """Averages over a player's listed runs."""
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


def lounge_percentiles(subs, key, identity, min_games=5, results=None):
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
        if val is None or key not in pool:
            out[stat] = None
            continue
        vals = [v[stat] for v in pool.values() if v[stat] is not None]
        better = sum(1 for v in vals if v > val)
        rank = better + 1
        n = len(vals)
        out[stat] = {'value': val, 'rank': rank, 'of': n,
                     'top_pct': max(1, math.ceil(rank / n * 100)) if n else None}
    return out


# ── per-weapon usage, map records ────────────────────────────────────────────

def weapon_usage(rows):
    """[{weapon, runs, avg_td, avg_kills, best_td}] by runs desc."""
    by = defaultdict(list)
    for r in rows:
        w = _s(_col(r, _WEAPON))
        if w:
            by[w].append(r)
    out = []
    for w, rs in by.items():
        st = career_stats(rs)
        tds = [_i(r[_TD]) for r in rs if _i(r[_TD]) is not None]
        out.append({'weapon': w, 'runs': st['games'], 'avg_td': st['avg_td'],
                    'avg_kills': st['avg_kills'], 'best_td': max(tds) if tds else None})
    out.sort(key=lambda x: (-x['runs'], x['weapon']))
    return out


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
