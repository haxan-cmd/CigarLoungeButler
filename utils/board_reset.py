"""Rules for the boards that start fresh when a mod runs /reset_boards. Pure, unit-tested.

A reset moves the placement boards' rows (weapons, their Kills boards, maps, Score) from
leaderboard_data to leaderboard_archive. After it, only runs submitted since then compete
for those boards. Feat boards are never reset. Marks and personal bests still read the
archived rows (db.get_archived_board_rows), so nobody loses either.
"""
from datetime import datetime, timedelta, timezone

from utils.boards import is_feat_board


def resets(board):
    """True for a board /reset_boards empties."""
    b = (board or '').strip()
    return bool(b) and (b == "Score" or not is_feat_board(b))


def _tagged(row, *tags):
    feats = (row[11] or '') if len(row) > 11 else ''
    return any(t in feats for t in tags)


def runs_since(subs, start):
    """Runs that may compete on the current boards. `start` is the last reset as
    'YYYY-MM-DD HH:MM:SS' (None = never reset, so every run counts). A Resubmit is an old
    game uploaded again, so it can't claim a spot on a fresh board."""
    if not start:
        return subs
    return [r for r in subs if (r[0] or '').strip()[:19] >= start and not _tagged(r, 'Resubmit')]


def board_year(start, tz=timezone.utc):
    """The year on boards that started at `start` ('YYYY-MM-DD HH:MM:SS' UTC): '2027' for a
    reset in 2027, or in the last days of 2026. None if they were never reset."""
    if not start:
        return None
    at = datetime.strptime(start[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
    return str((at.astimezone(tz) + timedelta(days=14)).year)


def record(board, live, archived, subs):
    """The best row a board has ever had, resets included, or None. A tie stays with the
    older row."""
    rows = alltime_rows([r for r in live if r[0] == board], [r for r in archived if r[0] == board], subs)
    return max(rows, key=lambda r: int(r[3]), default=None)


def alltime_rows(live, archived, subs):
    """Current + archived rows as one all-time set: each player's best per reset board.
    Runs that a mod unlisted after they were archived are dropped."""
    hidden = {(r[12] or '').strip() for r in subs if len(r) > 12 and _tagged(r, 'Unlisted')} - {''}
    best, out = {}, []
    for r in list(archived) + list(live):
        if not resets(r[0]):
            out.append(r)
            continue
        if (r[4] or '').strip() in hidden:
            continue
        key = (r[0], (r[2] or '').strip() or 'name:' + (r[1] or '').strip().lower())
        try:
            score = int(r[3])
        except (ValueError, TypeError):
            continue
        if key not in best or score > best[key][0]:
            best[key] = (score, r)
    return out + [r for _, r in best.values()]
