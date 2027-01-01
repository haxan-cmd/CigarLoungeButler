import io

import pytest

from utils import card as C


def new(words=5):
    return {'to': 'DC', 'title': 'Happy New Year', 'words': words, 'channel': 1, 'msgs': [9], 'parts': []}


def test_takes_the_first_words_as_typed():
    assert C.clean('you ABSOLUTE *maul* goblin, happy new year', 5) == 'you ABSOLUTE maul goblin, happy'
    assert C.clean('<:clown:123> https://x.y/z hi \U0001f602', 5) == ':clown: hi'
    assert C.clean('\U0001f602', 5) == '' and C.clean('caf\u00e9 z\u0336a\u0336', 5) == 'caf\u00e9 za'
    assert len(C.clean('a' * 500, 5)) == 30


def test_turns_and_refusals():
    c = new()
    assert C.add(c, 1, 10, 'A', 'I hope your', 1000) == 'added'
    assert C.add(c, 1, 10, 'A', 'I hope your', 5000) == 'empty'        # the same message twice
    assert C.add(c, 2, 10, 'A', 'knees', 1010) == 'wait'
    assert C.add(c, 3, 11, 'B', 'knees explode', 1011) == 'added'
    assert C.add(c, 4, 12, 'C', 'kill', 1012) == 'added'
    assert C.add(c, 5, 13, 'D', 'yourself', 1013) == 'no'              # built between two people
    assert C.add(c, 6, 12, 'C', 'gently', 1012 + C.SAME_PERSON_WAIT) == 'added'
    assert C.body(c) == 'I hope your knees explode kill gently' and C.signatures(c) == ['A', 'B', 'C']
    assert C.remove(c, 4) and not C.remove(c, 4) and C.body(c) == 'I hope your knees explode gently'


def test_fills_up():
    c, n = new(), 0
    while C.add(c, n, n, f'P{n}', 'several fairly ordinary words here', n) == 'added':
        n += 1
    assert C.full(c) and C.add(c, 999, 999, 'Z', 'more', 9999) == 'full' and len(C.body(c)) < C.MAX_CHARS + 160


def test_knows_when_it_is_his():
    assert C.for_butler({'to': 'Butler'}) and C.for_butler({'to': 'the butler'}) and not C.for_butler({'to': 'Ascension'})
    for yes in ('butler show us your card', "butler where's your new year\u2019s card", 'show the New Years card', 'butler post the card we wrote'):
        assert C.asks_for_his(yes), yes
    for no in ('butler show my card', 'refresh my registry card', 'your turn to submit', 'what is a registry card', 'the card is wrong'):
        assert not C.asks_for_his(no), no


def test_pictures():
    pytest.importorskip('matplotlib')
    Image = pytest.importorskip('PIL.Image')
    from utils.charts import render_card
    for parts, signed in (([], []), ([(1, 'hi')], ['A']), ([(i, 'W' * 30 + ' \u4f60\u597d w w w') for i in range(14)], ['N' * 30] * 40)):
        assert Image.open(io.BytesIO(render_card('Happy New Year', 'DC', parts, signed))).size == (1650, 1050)
