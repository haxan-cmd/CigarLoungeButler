"""Bounty special-challenge parsing.

The challenge is free text authored in /bounty_create and matched by regex, so a
reworded challenge can silently never qualify. These lock the wording contract.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.challenges import (describe, parse_special, parse_specials, parse_ts,
                              run_qualifies, special_weapon_ok)


FIELD_TEST = {
    'special_challenge': ('100 Takedowns and fewer than 10 deaths in a run, '
                          'complete 3 times using any bounty weapon'),
    'weapons': {w: {'current': 0, 'total': 3} for w in
                ['Falchion', 'Axe', 'Pick Axe', 'Goedendag',
                 'War Club', 'Maul', 'Polehammer', 'Two-Handed Hammer']},
}

# The pre-existing style: a weapon named in the text, no death cap, single run.
LEGACY = {
    'special_challenge': '100 Takedowns on Cat Claws (Katars)',
    'weapons': {'Katars': {'current': 0, 'total': 3}},
}

# Lethality style (Dealer's Choice): kills/takedowns %, no TD floor forced.
LETHALITY = {
    'special_challenge': '6 high lethality games using any bounty weapon',
    'weapons': {w: {'current': 0, 'total': 6} for w in
                ['Halberd', 'Greatsword', 'Spear', 'Rapier']},
}


def test_parses_all_four_fields():
    s = parse_special(FIELD_TEST)
    assert s['min_td'] == 100
    assert s['max_deaths'] == 10
    assert s['need'] == 3
    assert s['any_weapon'] is True


def test_legacy_challenge_unchanged():
    s = parse_special(LEGACY)
    assert s['min_td'] == 100
    assert s['max_deaths'] is None
    assert s['need'] == 1
    assert s['any_weapon'] is False


def test_no_challenge_is_none():
    assert parse_special({'special_challenge': ''}) is None
    assert parse_special({}) is None


def test_death_cap_phrasings():
    for phrase in ('fewer than 8 deaths', 'less than 8 deaths', 'under 8 deaths',
                   'sub 8 deaths', 'below 8 deaths', '<8 deaths'):
        s = parse_special({'special_challenge': f'100 takedowns, {phrase}'})
        assert s['max_deaths'] == 8, phrase


def test_repeat_count_phrasings():
    assert parse_special({'special_challenge': 'do it 4 times'})['need'] == 4
    assert parse_special({'special_challenge': 'complete 4 times'})['need'] == 4
    assert parse_special({'special_challenge': 'maul run x4'})['need'] == 4
    # Absent means once.
    assert parse_special({'special_challenge': '150 takedowns'})['need'] == 1


def test_any_weapon_matches_only_bounty_roster():
    s = parse_special(FIELD_TEST)
    assert special_weapon_ok(FIELD_TEST, s, 'Maul') is True
    assert special_weapon_ok(FIELD_TEST, s, 'maul') is True          # case-insensitive
    assert special_weapon_ok(FIELD_TEST, s, 'Two-Handed Hammer') is True
    assert special_weapon_ok(FIELD_TEST, s, 'Longsword') is False    # not on the bounty
    assert special_weapon_ok(FIELD_TEST, s, '') is False


def test_named_weapon_matches_text_only():
    s = parse_special(LEGACY)
    assert special_weapon_ok(LEGACY, s, 'Katars') is True
    assert special_weapon_ok(LEGACY, s, 'Maul') is False


def test_challenge_naming_no_real_weapon_never_qualifies():
    """The silent-failure case: reworded challenge, no weapon named, no 'any
    bounty weapon' phrase. Nothing can satisfy it."""
    b = {'special_challenge': '100 takedowns with a big stick',
         'weapons': {'Maul': {'total': 3}}}
    s = parse_special(b)
    assert s['any_weapon'] is False
    assert special_weapon_ok(b, s, 'Maul') is False


def test_run_qualifies_boundaries():
    s = parse_special(FIELD_TEST)
    ok = lambda td, dk, feats='': run_qualifies(FIELD_TEST, s, 'Maul', td, dk, feats)
    assert ok(100, 9) is True        # exactly at the TD floor, one under the cap
    assert ok(150, 0) is True
    assert ok(99, 0) is False        # below TD floor
    assert ok(100, 10) is False      # cap is strict: 10 deaths fails
    assert ok(100, 9, 'Resubmit') is False
    assert ok(100, 9, 'Triple, Resubmit') is False
    assert ok(100, 9, 'Triple') is True
    assert run_qualifies(FIELD_TEST, s, 'Longsword', 200, 0) is False


def test_run_qualifies_handles_dirty_values():
    s = parse_special(FIELD_TEST)
    assert run_qualifies(FIELD_TEST, s, 'Maul', '120', '4') is True   # strings
    assert run_qualifies(FIELD_TEST, s, 'Maul', None, None) is False
    assert run_qualifies(FIELD_TEST, s, 'Maul', 'abc', '4') is False


def test_parses_lethality_challenge():
    s = parse_special(LETHALITY)
    assert s['min_lethality'] == 60      # "high lethality" defaults to the sticker's 60%
    assert s['need'] == 6                # "6 ... games"
    assert s['any_weapon'] is True
    assert s['min_td'] == 0             # a lethality bounty doesn't force the 100-TD default


def test_explicit_lethality_percent():
    s = parse_special({'special_challenge': '5 games at 70% lethality using any bounty weapon'})
    assert s['min_lethality'] == 70
    assert s['need'] == 5


def test_excellent_lethality_sticker_wording():
    """The in-game sticker reads 'Excellent Lethality'; the count sits before an
    adjective, so a naive '(\\d+)\\s+games' misses it. Lock the sticker phrasing."""
    s = parse_special({'special_challenge':
                       '6 Excellent Lethality games using any bounty weapon'})
    assert s['min_lethality'] == 60
    assert s['need'] == 6
    assert s['any_weapon'] is True
    assert s['min_td'] == 0


def test_non_lethality_has_no_lethality_bar():
    assert parse_special(FIELD_TEST)['min_lethality'] is None
    assert parse_special(LEGACY)['min_lethality'] is None


def test_lethality_run_qualifies():
    s = parse_special(LETHALITY)
    q = lambda td, k: run_qualifies(LETHALITY, s, 'Halberd', td, 0, '', k)  # lethality = k/td %
    assert q(50, 30) is True     # 60% -> exactly at the bar
    assert q(50, 29) is False    # 58% -> under
    assert q(100, 70) is True    # 70%
    assert q(0, 0) is False      # no takedowns -> no lethality
    assert run_qualifies(LETHALITY, s, 'Longsword', 50, 0, '', 40) is False  # off-roster weapon
    assert q(50, 30) is True and run_qualifies(LETHALITY, s, 'Halberd', 50, 0, 'Resubmit', 40) is False


def test_describe_lethality():
    assert describe(parse_special(LETHALITY)) == '60%+ lethality x6'


def test_describe_is_compact_and_derived():
    """The card label comes from the parse, not the prose, so it can't drift
    from what is actually enforced."""
    assert describe(parse_special(FIELD_TEST)) == '100+ TD, <10 deaths x3'
    assert describe(parse_special(LEGACY)) == '100+ TD'
    assert describe(parse_special({'special_challenge': '150 takedowns twice, under 5 deaths'})) \
        == '150+ TD, <5 deaths'
    assert describe(None) == ''


def test_describe_fits_the_card_column():
    """Authored text is a sentence; the label has to stay near the 22-char
    column the weapon rows use."""
    assert len(describe(parse_special(FIELD_TEST))) <= 24
    assert len(FIELD_TEST['special_challenge']) > 60  # the thing we're replacing


# Takedown-games bonus (new): N games each clearing a TD floor, any bounty weapon.
# A sub-floor run still counts toward the main bounty; it just doesn't advance this.
TD_GAMES = {
    'special_challenge': '3 games with 125+ takedowns, any bounty weapon',
    'weapons': {w: {'current': 0, 'total': 3} for w in ['Maul', 'Halberd', 'Falchion']},
}


def test_td_games_bonus_fields():
    s = parse_special(TD_GAMES)
    assert s['min_td'] == 125          # the "+" floor, not the 100 default
    assert s['need'] == 3              # "3 games" -> three qualifying runs
    assert s['any_weapon'] is True
    assert s['max_deaths'] is None
    assert s['min_lethality'] is None


def test_td_games_phrasings_all_parse_125_x3():
    """Different ways an author might word the same bonus must all land on
    min_td=125, need=3 — and never read the 125 as the run count."""
    for txt in ('3 games with 125+ takedowns, any bounty weapon',
                '3 total 125 plus takedown games, any bounty weapon',
                '125+ takedowns x3, any bounty weapon',
                '125+ takedown game 3 times, any bounty weapon'):
        s = parse_special({'special_challenge': txt, 'weapons': {'Maul': {'total': 3}}})
        assert s['min_td'] == 125, txt
        assert s['need'] == 3, txt
        assert s['any_weapon'] is True, txt


def test_td_games_describe():
    assert describe(parse_special(TD_GAMES)) == '125+ TD x3'


def test_plain_td_floor_still_single_run():
    # No "games"/"times"/"x" -> one run, and the "+" floor is read.
    s = parse_special({'special_challenge': '125+ takedowns using Maul', 'weapons': {'Maul': {'total': 1}}})
    assert s['min_td'] == 125
    assert s['need'] == 1


# Kills-threshold bonus (new): a pure kill count, not takedowns.
KILLS_B = {'special_challenge': '100 kill game using any bounty weapon',
           'weapons': {w: {'total': 1} for w in ['Maul', 'Messer']}}
# Lobby-difficulty bonus (new): an Outmatched (or harder) game, via the tilt tag.
TILT_B = {'special_challenge': '1 outmatched lobby game, any bounty weapon',
          'weapons': {w: {'total': 1} for w in ['Maul', 'Messer']}}


def test_kills_challenge_fields():
    s = parse_special(KILLS_B)
    assert s['min_kills'] == 100
    assert s['min_td'] == 0          # a kills challenge doesn't also force 100 TD
    assert s['need'] == 1            # "100" is the kill floor, not the run count
    assert s['any_weapon'] is True


def test_kills_run_qualifies():
    s = parse_special(KILLS_B)
    q = lambda k: run_qualifies(KILLS_B, s, 'Maul', 40, 3, '', k)
    assert q(100) is True            # exactly at the floor
    assert q(120) is True
    assert q(99) is False
    assert run_qualifies(KILLS_B, s, 'Longsword', 40, 3, '', 150) is False  # off-roster weapon


def test_outmatched_challenge_fields():
    s = parse_special(TILT_B)
    assert s['min_tilt'] == 1        # Outmatched tier index
    assert s['min_td'] == 0
    assert s['need'] == 1


def test_outmatched_run_qualifies():
    s = parse_special(TILT_B)
    q = lambda feats: run_qualifies(TILT_B, s, 'Maul', 50, 3, feats, 20)
    assert q('Outmatched') is True
    assert q('Brutal') is True       # a harder lobby still counts
    assert q('Uphill') is False      # an easier one does not
    assert q('') is False
    assert q('Triple, Outmatched') is True


def test_describe_kills_and_tilt():
    assert '100+ kills' in describe(parse_special(KILLS_B))
    assert 'Outmatched+ lobby' in describe(parse_special(TILT_B))


def test_kill_share_not_mistaken_for_kills():
    # "kill share" must not trip the kills floor.
    s = parse_special({'special_challenge': '150 takedowns, 30 kill share minimum',
                       'weapons': {'Maul': {'total': 1}}})
    assert s['min_kills'] is None
    assert s['min_td'] == 150


def test_parse_specials_splits_two_bonuses():
    b = {'special_challenge': '100 kill game using any bounty weapon '
                              '|| 1 outmatched lobby game using any bounty weapon',
         'weapons': {'Maul': {'total': 1}}}
    specs = parse_specials(b)
    assert len(specs) == 2
    assert specs[0]['min_kills'] == 100 and specs[0]['min_tilt'] is None
    assert specs[1]['min_tilt'] == 1 and specs[1]['min_kills'] is None


def test_parse_specials_single_and_empty():
    assert len(parse_specials({'special_challenge': '150 takedowns', 'weapons': {}})) == 1
    assert parse_specials({'special_challenge': '', 'weapons': {}}) == []
    assert parse_specials({}) == []


def test_parse_ts_formats():
    assert parse_ts('2026-07-20 13:04 UTC').year == 2026
    assert parse_ts('2026-07-20 14:22:31').hour == 14
    assert parse_ts('2026-07-20').day == 20
    assert parse_ts('') is None
    assert parse_ts('not a date') is None
