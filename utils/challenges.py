"""utils/challenges.py — pure parsing for bounty special challenges.

The special challenge is authored as free text in /bounty_create, then matched
by regex. Keeping that logic here (no discord, no db) means it can be unit
tested, the same way utils/parsing.py and utils/ranks.py are.
"""
from datetime import datetime
import re

# Lobby-difficulty tiers (the tags the tilt system writes onto the feats column),
# easiest -> hardest. Naming a tier in a challenge means "that tier OR harder" counts.
_TILT_ORDER = ['Uphill', 'Outmatched', 'Brutal']


def parse_ts(raw):
    """Best-effort parse of a stored timestamp string to a naive UTC datetime."""
    if not raw:
        return None
    s = str(raw).strip().replace('UTC', '').strip()
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_special(bounty):
    """Break the special-challenge text into machine-checkable parts.

    Returns None when there is no challenge, else a dict:
      text        lowercased challenge string
      min_td      takedowns a run must reach (default 100)
      max_deaths  deaths a run must stay UNDER, or None if unconstrained
      need        how many qualifying runs are required (default 1)
      any_weapon  True when the challenge accepts any weapon on the bounty
    """
    sc = (bounty.get('special_challenge') or '').lower()
    if not sc:
        return None
    # Takedown floor. Accept a trailing "+" or "plus" so "125+ takedowns" and
    # "125 plus takedowns" both read as 125 (not the 100 default).
    td = re.search(r'(\d+)\s*(?:\+|plus)?\s*takedown', sc)
    deaths = re.search(r'(?:fewer than|less than|under|sub|below|<)\s*(\d+)\s*death', sc)
    # "Deathless" means a 0-death run — same as "under 1 death". It's auto-tracked from the
    # scoreboard's death count, and (like a lethality challenge) it doesn't drag in the
    # 100-TD default, so "1 deathless game using Halberd" counts any no-death Halberd run.
    has_deathless = 'deathless' in sc
    # Lethality (kills / takedowns, as a %). "high lethality" defaults to the same 60%
    # bar as the in-game high-lethality sticker; "70% lethality" sets an explicit one.
    has_leth = 'lethal' in sc
    leth_num = re.search(r'(\d+)\s*%\s*(?:\+|or more|or higher)?\s*lethal', sc)
    min_lethality = (int(leth_num.group(1)) if leth_num else 60) if has_leth else None
    # Kills floor — a pure kill count, distinct from the takedown floor and the lethality
    # ratio. "100 kill game", "100+ kills". The (?!...share) guard avoids "kill share".
    kills_m = re.search(r'(\d+)\s*(?:\+|plus)?\s*kills?\b(?!\s*share)', sc)
    min_kills = int(kills_m.group(1)) if kills_m else None
    # Lobby-difficulty requirement from the tilt tags. Naming a tier means that tier OR
    # harder qualifies, so an Outmatched bounty also accepts a Brutal game.
    _named_tiers = [i for i, _n in enumerate(_TILT_ORDER) if _n.lower() in sc]
    min_tilt = min(_named_tiers) if _named_tiers else None

    # How many qualifying runs are required. Prefer an explicit multiplier ("x3",
    # "3 times"). Otherwise, when the text talks about "games"/"runs" (or it's any
    # lethality challenge), take the first count-like number that ISN'T one of the
    # threshold values we already parsed (takedowns / deaths / lethality %). That lets
    # "3 games with 125+ takedowns, any bounty weapon" read as need=3 without mistaking
    # the 125 for the count, while a plain "125+ takedowns" stays at need=1.
    need = 1
    mult = re.search(r'\bx\s*(\d+)\b', sc) or re.search(r'(\d+)\s*times\b', sc)
    if mult:
        need = max(1, int(mult.group(1)))
    elif has_leth or re.search(r'\b(?:games?|runs?)\b', sc):
        _used = set()
        if td:
            _used.add(int(td.group(1)))
        if deaths:
            _used.add(int(deaths.group(1)))
        if leth_num:
            _used.add(int(leth_num.group(1)))
        if min_kills is not None:
            _used.add(min_kills)
        for _m in re.finditer(r'(\d+)', sc):
            _n = int(_m.group(1))
            if _n in _used:
                continue
            if sc[_m.end():_m.end() + 1] == '%':   # a stray percentage, not a run count
                continue
            need = max(1, _n)
            break

    return {
        'text': sc,
        # Require the 100-TD default ONLY for a plain takedown challenge; a lethality,
        # deathless, kills, or lobby-difficulty challenge sets its own bar and shouldn't
        # also force 100 takedowns.
        'min_td': int(td.group(1)) if td else (
            0 if (has_leth or has_deathless or min_kills is not None or min_tilt is not None) else 100),
        # "under N deaths" sets N; a worded "deathless" means 0 deaths (max_deaths=1 -> the
        # run must have fewer than 1 death).
        'max_deaths': int(deaths.group(1)) if deaths else (1 if has_deathless else None),
        'need': need,
        'any_weapon': ('any bounty weapon' in sc) or ('any weapon' in sc),
        'min_lethality': min_lethality,
        'min_kills': min_kills,
        'min_tilt': min_tilt,
    }


def parse_specials(bounty):
    """Split a multi-part special challenge into a LIST of specs, one per earnable bonus.
    Parts are separated by '||'. A single-part challenge yields a one-element list, and a
    bounty with no challenge yields []. Each part is parsed independently via parse_special,
    sharing the bounty's weapon roster (so 'any bounty weapon' resolves the same)."""
    raw = (bounty.get('special_challenge') or '').strip()
    if not raw:
        return []
    specs = []
    for part in (p.strip() for p in raw.split('||')):
        if not part:
            continue
        s = parse_special({'special_challenge': part, 'weapons': bounty.get('weapons') or {}})
        if s:
            specs.append(s)
    return specs


def describe(spec):
    """Short label for the challenge, built from what was actually parsed.

    The authored text is a sentence and runs far past the weapon column on a
    player card. This stays compact and, because it is derived from the parse
    rather than the prose, it cannot drift from what is being enforced.
    """
    if not spec:
        return ''
    bits = []
    if spec.get('min_lethality') is not None:
        bits.append(f"{spec['min_lethality']}%+ lethality")
    if spec['min_td']:
        bits.append(f"{spec['min_td']}+ TD")
    if spec.get('min_kills'):
        bits.append(f"{spec['min_kills']}+ kills")
    if spec['max_deaths'] is not None:
        bits.append("deathless" if spec['max_deaths'] == 1 else f"<{spec['max_deaths']} deaths")
    if spec.get('min_tilt') is not None:
        bits.append(f"{_TILT_ORDER[spec['min_tilt']]}+ lobby")
    if not bits:
        bits.append(f"{spec['min_td']}+ TD")
    label = ', '.join(bits)
    if spec['need'] > 1:
        label += f" x{spec['need']}"
    return label


def special_weapon_ok(bounty, spec, weapon):
    """Does this weapon satisfy the challenge? Either it is named in the challenge
    text, or the challenge accepts any weapon on the bounty roster."""
    if not weapon:
        return False
    w = weapon.strip().lower()
    if spec['any_weapon']:
        return any(w == str(k).strip().lower() for k in (bounty.get('weapons') or {}))
    return w in spec['text']


def run_qualifies(bounty, spec, weapon, takedowns, deaths, feats='', kills=0):
    """Does a single submission satisfy the challenge? Resubmits never count,
    matching how they are excluded from bounty progress elsewhere."""
    if 'resubmit' in (feats or '').lower():
        return False
    if not special_weapon_ok(bounty, spec, weapon):
        return False
    try:
        td = int(takedowns) if takedowns else 0
        dk = int(deaths) if deaths else 0
        k = int(kills) if kills else 0
    except (ValueError, TypeError):
        return False
    if td < spec['min_td']:
        return False
    if spec['max_deaths'] is not None and dk >= spec['max_deaths']:
        return False
    # Lethality = kills / takedowns %, same formula as the high-lethality sticker.
    _ml = spec.get('min_lethality')
    if _ml is not None:
        if td <= 0 or (k / td * 100) < _ml:
            return False
    # Pure kills floor (e.g. a 100-kill game).
    _mk = spec.get('min_kills')
    if _mk is not None and k < _mk:
        return False
    # Lobby-difficulty floor: the run's feats must carry a tilt tag at least this hard.
    _mt = spec.get('min_tilt')
    if _mt is not None:
        _f = feats or ''
        if not any(_TILT_ORDER[i] in _f for i in range(_mt, len(_TILT_ORDER))):
            return False
    return True
