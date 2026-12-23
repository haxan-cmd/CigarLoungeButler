"""Pure lobby-tilt difficulty logic: orientation, role baseline, band lookup.

Single source of truth for the difficulty ladder so the submission blurb label
and the mark payout can never drift apart. No side effects; unit-tested in
tests/test_tilt.py.

'Tilt' is the raw kill gap between the two banner totals, as a percent of the
smaller team, signed from the submitting player's own side (positive = your
team outkilled them). The ladder grades this raw gap the same for attack and
defence: Chiv is imbalanced by design, so we show the honest gap rather than
correcting for role. The role baseline is kept at 0 (adjusted == raw) so the
plumbing stays in place if we ever revisit it. The hard (negative) tail pays
valor marks; the easy tail is label-only.
"""
import config


def orientation(map_name, faction):
    """('Attack' | 'Defense' | None) for a run, from config.MAP_ATTACK_DEFENSE.
    Map names are matched by substring so the full display name ('The Fall of
    Lionspire') resolves against the short table key ('Lionspire')."""
    if not map_name or not faction:
        return None
    ml = str(map_name).lower()
    for key, pair in (getattr(config, 'MAP_ATTACK_DEFENSE', {}) or {}).items():
        if key.lower() in ml:
            att, dfd = pair
            if faction == att:
                return 'Attack'
            if faction == dfd:
                return 'Defense'
            return None
    return None


def baseline(orient):
    """Median kill-gap % a posted run shows for this role. 0 when unknown, so an
    unclassifiable lobby falls back to raw tilt rather than a wrong adjustment."""
    if orient == 'Attack':
        return getattr(config, 'TILT_BASELINE_ATTACK', 0)
    if orient == 'Defense':
        return getattr(config, 'TILT_BASELINE_DEFENSE', 0)
    return 0


def raw_tilt(team_total, enemy_total):
    """Kill-gap % relative to the smaller team, or None if totals are unusable.
    Positive = your team outkilled them."""
    if not isinstance(team_total, int) or not isinstance(enemy_total, int):
        return None
    if not (0 < team_total <= 3000 and 0 < enemy_total <= 3000):
        return None
    return round((team_total - enemy_total) / min(team_total, enemy_total) * 100)


def adjusted(raw, map_name, faction):
    """Raw tilt minus the role baseline. None passes through untouched."""
    if raw is None:
        return None
    return raw - baseline(orientation(map_name, faction))


def band(adjusted_tilt):
    """The band for an adjusted tilt value, as a dict: name, emoji, marks, tag.
    Scans config.TILT_BANDS top-down (hardest edges last) and returns the first
    band whose low edge the value clears."""
    bands = config.TILT_BANDS
    for low, name, emoji, marks, tag in bands:
        if adjusted_tilt >= low:
            return {'name': name, 'emoji': emoji, 'marks': marks, 'tag': tag}
    low, name, emoji, marks, tag = bands[-1]
    return {'name': name, 'emoji': emoji, 'marks': marks, 'tag': tag}


def lobby_line(team_total, enemy_total, map_name, faction):
    """The post's difficulty line, e.g. "🟠 Outmatched lobby (-39% · def)", or None."""
    raw = raw_tilt(team_total, enemy_total)
    if raw is None:
        return None
    b = band(adjusted(raw, map_name, faction))
    side = {'Attack': ' · atk', 'Defense': ' · def'}.get(orientation(map_name, faction), '')
    return f"{b['emoji']} {b['name']} lobby ({raw:+d}%{side})"


def line_side(text):
    """'Attack' / 'Defense' as stated by a post's difficulty line, or None."""
    import re
    said = re.search(r'lobby \([+-]?\d+% · (atk|def)\)', text or '')
    return {'atk': 'Attack', 'def': 'Defense'}[said.group(1)] if said else None


def line_is_other_side(text, map_name, faction):
    """True if a post's difficulty line was written for the other team (it says atk, the run
    now defends): the faction was corrected after the line was made."""
    said, now = line_side(text), orientation(map_name, faction)
    return bool(said and now and said != now)


def tag_marks():
    """{feat_tag: bonus_marks} for every band that carries a tag. The mark calc
    reads the feats column, so this is how a stored tag maps back to marks."""
    return {tag: marks for (_lo, _nm, _em, marks, tag) in config.TILT_BANDS if tag}


def card_badges():
    """[(tag, emoji)] for the difficulty tags that earn a counting card badge,
    in ladder order (hardest last)."""
    want = getattr(config, 'TILT_CARD_BADGES', ())
    out = []
    for (_lo, _nm, emoji, _mk, tag) in config.TILT_BANDS:
        if tag in want and (tag, emoji) not in out:
            out.append((tag, emoji))
    return out
