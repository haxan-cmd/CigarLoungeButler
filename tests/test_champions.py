from utils import champions as C


def board(weapon, td, kills):
    """Rows for both boards from {id: score}."""
    return ([[weapon, f'P{i}', i, str(s), 'L', weapon] for i, s in td.items()]
            + [[f'{weapon} Kills', f'P{i}', i, str(s), 'L', weapon] for i, s in kills.items()])


REST = {'6': 50, '7': 49, '8': 48, '9': 47}


def test_needs_both_records():
    out = C.standings(board('Messer', {'1': 160, **REST}, {'1': 90, **REST})
                      + board('Maul', {'1': 160, **REST}, {'2': 90, **REST}))
    assert out == {'Messer': {'key': '1', 'name': 'P1', 'td': 160, 'kills': 90}, 'Maul': None}


def test_one_run_is_enough_but_only_on_weapon_boards():
    assert C.standings(board('Messer', {'1': 160}, {'1': 90}))['Messer']['key'] == '1'
    rows = []
    for name in ('Falmire - Agatha', '100 Kills', 'Score', 'Knife'):
        rows += board(name, {'1': 160, **REST}, {'1': 90})
    assert C.standings(rows) == {}
    assert C.standings(board('Messer', {'1': 160, **REST}, {})) == {'Messer': None}


def test_matching_a_record_does_not_take_it():
    rows = board('Messer', {'1': 160, '2': 160, **REST}, {'1': 90, '2': 90, **REST})
    assert C.standings(rows)['Messer']['key'] == '1'
    assert C.standings(rows, {'Messer': '2'})['Messer']['key'] == '2'
