"""
utils/champions.py: who is a weapon's Champion, meaning #1 on both its takedown and its kill
board. Pure and unit-tested; cogs/champions.py hands out the roles.
"""
from utils import boards as _boards

MIN_PLAYERS = 5     # on the takedown board, so the first run on an empty board wins nothing


def _score(row):
    try:
        return int(float(row[3] or 0))
    except (ValueError, TypeError):
        return 0


def _key(row):
    return (row[2] or '').strip() or 'name:' + (row[1] or '').strip().lower()


def _leaders(rows):
    """{key: row} of everyone on the top score, in board order."""
    best = max(map(_score, rows), default=0)
    return {_key(r): r for r in rows if best > 0 and _score(r) == best}


def standings(board_rows, holders=None):
    """{weapon: {'key', 'name', 'td', 'kills'} or None} for every weapon board with enough
    players on it. None = nobody holds both. `board_rows` are leaderboard_data rows, `holders`
    {weapon: key} the current Champions: matching a record doesn't take it off them. Weapons
    missing from the answer (a board just reset, say) are to be left as they are."""
    by = {}
    for r in board_rows:
        by.setdefault(r[0], []).append(r)
    out = {}
    for weapon, rows in by.items():
        if (_boards.is_feat_board(weapon) or _boards.is_map_board(weapon) or _boards.is_kills_board(weapon)
                or len({_key(r) for r in rows}) < MIN_PLAYERS):
            continue
        td, kills = _leaders(rows), _leaders(by.get(f'{weapon} Kills', []))
        both = [k for k in td if k in kills]
        mine = (holders or {}).get(weapon)
        k = mine if mine in both else next(iter(both), None)
        out[weapon] = k and {'key': k, 'name': (td[k][1] or '').strip(),
                             'td': _score(td[k]), 'kills': _score(kills[k])}
    return out
