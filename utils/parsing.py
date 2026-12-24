"""Pure text-parsing helpers (no discord/db/AI imports) so they're unit-testable.

parse_submission_text reads a caption like "resubmit poleman halberd" and pulls
out (weapon, subclass). Matching is whole-word/phrase based — NOT substring — so
names and chatter ("Axel", "he mauled us", "knightly") don't mis-detect a weapon
or class. Fuzzy fallback is restricted to longer aliases with a tight cutoff for
the same reason.
"""
import re
from datetime import datetime, timezone
from difflib import get_close_matches
from functools import lru_cache

import config


@lru_cache(maxsize=65536)
def utc_ts(text: str) -> float:
    """'YYYY-MM-DD HH:MM:SS' (naive UTC, as submission rows store it) -> epoch seconds.
    Raises ValueError on anything else, exactly like strptime. Cached, and the common
    shape skips strptime: the season stats parse EVERY run once per season, and that
    parsing was most of the Hall of Fame's build time."""
    if len(text) == 19 and text[4] == text[7] == '-' and text[10] == ' ':
        dt = datetime.fromisoformat(text)
    else:
        dt = datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
    return dt.replace(tzinfo=timezone.utc).timestamp()


def _whole_match(text_lower: str, alias: str) -> bool:
    """True if alias appears as a whole word/phrase (bounded by non-word chars)."""
    return re.search(r'(?<!\w)' + re.escape(alias) + r'(?!\w)', text_lower) is not None


# All truthy forms a submission's VIP cell can carry. The column is BOOLEAN now but
# was text ('Yes'/'No') in the Sheets era, and the list-of-strings conversion renders
# a bool as 'True'/'False' — so different write paths leave 'yes' / 'true' / '1'. Some
# boards checked only 'yes' and silently treated a 'True'-era VIP run as NON-vip; route
# EVERY vip check through this so the classification can't split.
_VIP_TRUE = ('yes', 'true', '1')


def is_vip(cell) -> bool:
    """True if a submission's VIP cell (e.g. row[10]) marks a VIP run — accepts the
    full superset of truthy forms so VIP is classified identically everywhere."""
    return str(cell if cell is not None else '').strip().lower() in _VIP_TRUE


def parse_submission_text(text):
    text_lower = (text or '').lower().strip()
    words = text_lower.split()
    detected_weapon = None
    detected_subclass = None

    # 1. Whole-word/phrase alias match (longest-first so "war axe" beats "axe").
    for alias in sorted(config.WEAPON_ALIASES.keys(), key=len, reverse=True):
        if _whole_match(text_lower, alias):
            detected_weapon = config.WEAPON_ALIASES[alias]
            break

    # 2. Fuzzy fallback — only aliases >= 5 chars, tight cutoff, so short aliases
    #    (axe/van/mace/dane) don't catch words like axel/axed/mauled/daned.
    if not detected_weapon:
        long_aliases = [a for a in config.WEAPON_ALIASES if len(a) >= 5]
        for word in words:
            if len(word) < 5:
                continue
            m = get_close_matches(word, long_aliases, n=1, cutoff=0.86)
            if m:
                detected_weapon = config.WEAPON_ALIASES[m[0]]
                break
        if not detected_weapon:
            for i in range(len(words) - 1):
                phrase = words[i] + ' ' + words[i + 1]
                m = get_close_matches(phrase, long_aliases, n=1, cutoff=0.86)
                if m:
                    detected_weapon = config.WEAPON_ALIASES[m[0]]
                    break

    detected_parent = None
    # 3. Whole-word alias match for subclass.
    for alias in sorted(config.SUBCLASS_ALIASES.keys(), key=len, reverse=True):
        if _whole_match(text_lower, alias):
            raw = config.SUBCLASS_ALIASES[alias]
            if raw in config.PARENT_TO_SUBCLASSES:
                detected_parent = raw
            else:
                detected_subclass = raw
            break

    # 4. Fuzzy fallback for subclass (same tightening).
    if not detected_subclass and not detected_parent:
        long_sub = [a for a in config.SUBCLASS_ALIASES if len(a) >= 5]
        for word in words:
            if len(word) < 5:
                continue
            m = get_close_matches(word, long_sub, n=1, cutoff=0.86)
            if m:
                raw = config.SUBCLASS_ALIASES[m[0]]
                if raw in config.PARENT_TO_SUBCLASSES:
                    detected_parent = raw
                else:
                    detected_subclass = raw
                break

    # Parent class + weapon -> resolve the unique subclass automatically
    # (e.g. "knight" + Messer -> Crusader, the only Knight with Messer).
    if detected_parent and detected_weapon:
        subs = config.PARENT_TO_SUBCLASSES[detected_parent]
        candidates = [s for s in subs if detected_weapon in config.CLASS_WEAPON_MAP.get(s, [])]
        if len(candidates) == 1:
            detected_subclass = candidates[0]

    # If the detected weapon isn't valid for the detected subclass but the subclass has a
    # single more-specific variant of it (e.g. "Spear" -> "One-Handed Spear" for Guardian),
    # correct it. Guards against a short weapon name stealing an invalid class/weapon combo.
    if detected_subclass and detected_weapon:
        _scw = config.CLASS_WEAPON_MAP.get(detected_subclass, [])
        if detected_weapon not in _scw:
            _alt = [w for w in _scw if w.endswith(detected_weapon) or detected_weapon.endswith(w)]
            if len(_alt) == 1:
                detected_weapon = _alt[0]

    return detected_weapon, detected_subclass


def md_safe(s):
    """Strip the characters a user-controlled name could use to break out of Discord
    markdown link TEXT ('[name](url)') and inject their own hyperlink. Only removes the
    square brackets that delimit link text — parens etc. render harmlessly as literals,
    so legit names like 'Brittany (OF)' are untouched. Applied wherever a name is placed
    in the [text](url) label position (boards, cards, blurbs, Butler links)."""
    if not s:
        return s
    return str(s).replace('[', '').replace(']', '')


# Emoji and the joiners/modifiers that go with them.
_EMOJI_RUN = re.compile('[\U0001F000-\U0001FAFF\U000E0020-\U000E007F\u2190-\u21FF\u2300-\u23FF'
                        '\u2460-\u24FF\u25A0-\u27BF\u2900-\u297F\u2B00-\u2BFF\u3030\u303D\u3297\u3299'
                        '\u00A9\u00AE\u2122\u200D\u20E3\uFE0F]+')


def chat_link(text, url):
    """'[text](url)' for an ordinary message. There Discord prints the raw markdown if the
    label holds an emoji (embeds don't mind), so only the longest emoji-free part is linked:
    'Arod927 Devolved 🤡' -> '[Arod927 Devolved](url) 🤡'. No such part, no link."""
    s = md_safe(text) or ''
    part = max((p.strip() for p in _EMOJI_RUN.split(s)), key=len)
    return s.replace(part, f'[{part}]({url})', 1) if part else s
