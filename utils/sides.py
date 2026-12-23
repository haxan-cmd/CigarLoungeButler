"""Which side of the scoreboard is the submitter on?

When someone plays under an alias the reader can pick another player's row, sometimes one
on the other team. Correcting the numbers and the faction fixes the run itself, but the
teammates, enemies and kill totals were all recorded from the wrong side. These helpers
find the player's real row by its corrected numbers and turn the lobby round. Pure.
"""
from utils.tilt import raw_tilt

_MAX = 600      # a bigger takedown/kill count is another column misread
_PAIRS = (('team_scores', 'enemy_scores'), ('team_kills', 'enemy_kills'), ('team_names', 'enemy_names'))
_OTHER = {'team': 'enemy', 'enemy': 'team'}


def _find(rows, td, k):
    """Index of the (td, k) row, allowing a small misread in one of the two. None if absent."""
    def close(a, b):
        return isinstance(a, int) and abs(a - b) <= 3
    for test in (lambda t, x: t == td and x == k,
                 lambda t, x: (t == td and close(x, k)) or (x == k and close(t, td))):
        for i, (t, x) in enumerate(rows):
            if test(t, x):
                return i
    return None


def fix_vision(vd, td, k):
    """Correct a parsed scorecard in place once the player has confirmed their numbers.
    Returns the name on their row: the name read if the numbers stand, the name on the row
    that does match if they were corrected, or None if that row can't be found."""
    if vd.get('takedowns') is None or vd.get('kills') is None:
        return vd.get('name')
    if (vd['takedowns'], vd['kills']) == (td, k):
        return vd.get('name')
    if _find([(vd['takedowns'], vd['kills'])], td, k) is None:
        vd['score'] = None                   # more than a misread digit: another player's score

    def rows(side):
        t, x = list(vd.get(f'{side}_scores') or []), list(vd.get(f'{side}_kills') or [])
        return list(zip(t, x)) if len(t) == len(x) else []
    at = _find(rows('team'), td, k)
    if at is None:
        at = _find(rows('enemy'), td, k)
        if at is None:
            return None
        for a, b in _PAIRS:
            vd[a], vd[b] = vd.get(b) or [], vd.get(a) or []
        vd['team_total_kills'], vd['enemy_total_kills'] = vd.get('enemy_total_kills'), vd.get('team_total_kills')
        vd['best_teammate_takedown'] = None
    names = list(vd.get('team_names') or [])
    name = names[at] if at < len(names) else None
    for key, _ in _PAIRS:                    # their own row is not a teammate
        vals = list(vd.get(key) or [])
        if at < len(vals):
            vals.pop(at)
        vd[key] = vals
    return name


def on_enemy_side(roster, td, k):
    """True if a row like the submitter's is listed with the enemies and not the team. On its
    own that can be chance: an opponent may simply have the same numbers."""
    def has(side):
        return _find([(e.get('td'), e.get('k')) for e in roster or [] if e.get('side') == side], td, k) is not None
    return has('enemy') and not has('team')


def fix_saved(roster, team_total, enemy_total, td, k, faction_flipped):
    """The same for a saved run being edited, called only when something says the sides may be
    wrong (numbers or faction corrected). roster: [{'name','side','td','k'}].
    Returns the lobby fields to rewrite, or {} if the recorded sides are right."""
    roster = [dict(e) for e in roster or []]

    def on(side):
        return [e for e in roster if e.get('side') == side]
    turned = False
    if on_enemy_side(roster, td, k):
        at = _find([(e.get('td'), e.get('k')) for e in on('enemy')], td, k)
        roster.remove(on('enemy')[at])
        for e in roster:
            e['side'] = _OTHER.get(e.get('side'), e.get('side'))
        turned = True

    # The totals: whichever way round agrees with the kills listed on each side. Without a
    # clear answer, a faction corrected to the other team means they were the wrong way.
    # If the totals and the names agree with each other and the faction was still corrected,
    # both were read from the wrong side, even if the player's own row can't be made out.
    swap = faction_flipped or turned
    if team_total and enemy_total:
        mine = (k or 0) + sum(e.get('k') or 0 for e in on('team'))
        theirs = sum(e.get('k') or 0 for e in on('enemy'))
        if on('team') and on('enemy'):
            as_is = abs(team_total - mine) + abs(enemy_total - theirs)
            turned_round = abs(enemy_total - mine) + abs(team_total - theirs)
            if abs(as_is - turned_round) > 0.15 * (team_total + enemy_total):
                swap = turned_round < as_is
                if faction_flipped and not turned and not swap:
                    swap = turned = True
                    for e in roster:
                        e['side'] = _OTHER.get(e.get('side'), e.get('side'))
        if swap:
            team_total, enemy_total = enemy_total, team_total
    if not (swap or turned):
        return {}

    out = {}
    if team_total and enemy_total:
        out.update(team_total_kills=team_total, enemy_total_kills=enemy_total,
                   tilt=raw_tilt(team_total, enemy_total))
        if k and team_total >= max(k, td or 0):
            out['team_kill_share'] = round(k / team_total * 100, 1)
    if turned:
        out['roster'] = roster
        tds = [e['td'] for e in on('team') if isinstance(e.get('td'), int) and 0 < e['td'] <= _MAX]
        ks = [e['k'] for e in on('team') if isinstance(e.get('k'), int) and 0 <= e['k'] <= _MAX]
        if tds:
            out.update(second_place_td=max(tds), team_size=len(tds) + 1,
                       team_rank=sum(t >= td for t in tds) + 1,
                       team_td_ratio=round(td / (sum(tds) / len(tds)), 3),
                       team_td_share=round(td / (td + sum(tds)) * 100, 1))
        if ks:
            out['best_teammate_kill'] = max(ks)
    return out
