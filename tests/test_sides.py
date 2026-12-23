"""A scorecard read from the wrong player's row, on the wrong team (Shieldy on an alias)."""
from utils import sides as S
from utils import tilt


def card():
    """Read as 'bokabonk' of Mason (493 kills). The player is 'alt', 105/56 for Agatha (683)."""
    return {'name': 'bokabonk', 'takedowns': 90, 'kills': 40, 'score': 20000,
            'team_scores': [68, 50], 'team_kills': [33, 20], 'team_names': ['m1', 'm2'],
            'enemy_scores': [120, 105, 80], 'enemy_kills': [70, 56, 30], 'enemy_names': ['a1', 'alt', 'a2'],
            'team_total_kills': 493, 'enemy_total_kills': 683, 'best_teammate_takedown': 68}


def test_numbers_that_stand_change_nothing():
    vd = card()
    assert S.fix_vision(vd, 90, 40) == 'bokabonk' and vd == card()


def test_corrected_to_a_row_on_the_other_team():
    vd = card()
    assert S.fix_vision(vd, 105, 56) == 'alt'
    assert (vd['team_total_kills'], vd['enemy_total_kills']) == (683, 493)
    assert (vd['team_scores'], vd['team_kills'], vd['team_names']) == ([120, 80], [70, 30], ['a1', 'a2'])
    assert vd['enemy_names'] == ['m1', 'm2']
    assert vd['score'] is None and vd['best_teammate_takedown'] is None


def test_corrected_to_a_teammates_row():
    vd = card()
    assert S.fix_vision(vd, 68, 33) == 'm1'
    assert vd['team_total_kills'] == 493 and vd['team_names'] == ['m2']


def test_a_fixed_typo_keeps_the_score_but_an_unknown_row_learns_no_name():
    vd = card()
    assert S.fix_vision(vd, 90, 41) is None
    assert vd['score'] == 20000 and vd['team_total_kills'] == 493
    assert S.fix_vision({'name': 'x', 'takedowns': None, 'kills': None}, 5, 5) == 'x'


def roster(own_side='enemy'):
    rows = [('m1', 'team', 68, 33), ('m2', 'team', 50, 20), ('m3', 'team', 40, 300),
            ('a1', 'enemy', 120, 70), ('a2', 'enemy', 80, 30), ('a3', 'enemy', 60, 500)]
    rows += [('alt', own_side, 105, 56)] if own_side else []
    return [dict(zip(('name', 'side', 'td', 'k'), r)) for r in rows]


def test_saved_run_is_turned_round():
    # Works whether or not this is the edit that changed the faction.
    for flipped in (True, False):
        f = S.fix_saved(roster(), 493, 683, 105, 56, flipped)
        assert (f['team_total_kills'], f['enemy_total_kills'], f['tilt']) == (683, 493, 39)
        assert f['team_kill_share'] == 8.2
        assert (f['second_place_td'], f['best_teammate_kill'], f['team_size'], f['team_rank']) == (120, 500, 4, 2)
        assert {e['name'] for e in f['roster'] if e['side'] == 'team'} == {'a1', 'a2', 'a3'}
        assert S.fix_saved(f['roster'], 683, 493, 105, 56, False) == {}      # and stays put


def test_right_row_with_the_wrong_team_label():
    """Only the faction was misread: teammates are right, so only the totals turn."""
    f = S.fix_saved(roster(None), 683, 493, 105, 56, True)
    assert f['team_total_kills'] == 493 and 'roster' not in f and 'second_place_td' not in f
    # Totals and names agree with each other: both came from the wrong side, so both turn.
    f = S.fix_saved(roster(None), 493, 683, 105, 56, True)
    assert f['team_total_kills'] == 683 and f['second_place_td'] == 120


def test_without_a_roster_the_faction_decides():
    assert S.fix_saved([], 493, 683, 105, 56, False) == {}
    assert S.fix_saved(None, 493, 683, 105, 56, True)['tilt'] == 39
    assert S.fix_saved([], None, None, 105, 56, True) == {}


def test_lobby_line():
    assert tilt.lobby_line(493, 683, 'Rudhelm', 'Mason') == '🟠 Outmatched lobby (-39% · def)'
    assert 'Favoured' in tilt.lobby_line(683, 493, 'Rudhelm', 'Agatha')
    assert tilt.lobby_line(None, 5, 'Rudhelm', 'Mason') is None


def test_post_written_for_the_other_team():
    line = '*🟠 Outmatched lobby (-39% · def)*'
    assert tilt.line_is_other_side(line, 'Rudhelm', 'Agatha')
    assert not tilt.line_is_other_side(line, 'Rudhelm', 'Mason')
    assert not tilt.line_is_other_side('no lobby line', 'Rudhelm', 'Agatha')
    assert S.on_enemy_side(roster(), 105, 56) and not S.on_enemy_side(roster('team'), 105, 56)
