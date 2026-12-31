"""The daily Gazette: which runs make it, and what the chat summary may print."""
import json
from datetime import datetime, timedelta

from utils import gazette as G


def row(name, td, k, feats='', mate=0, score=12000, vip=''):
    r = [''] * 27
    r[1] = r[2] = name
    r[3], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[22], r[24] = (
        'Maul', 'Falmire', 'Agatha', str(td), str(k), '10', vip, feats, str(mate or ''), str(score))
    return r


def names(rows):
    return [r[1] for r in rows]


def test_every_hundred_beats_a_tidy_game_with_a_big_carry():
    # INCIDENT: the carry bonus (3 points a kill) let 144/78 outrank 100-kill games.
    runs = [row('Carry', 145, 95, mate=20), row('Plain', 190, 80)] + [row(f'H{i}', 130 + i, 100 + i) for i in range(4)]
    top, rest = G.pick(runs)
    assert names(top)[:4] == ['H3', 'H2', 'H1', 'H0'] and names(top)[4:] == ['Carry'] and not rest


def test_triple_leads_and_leftover_milestones_are_listed():
    runs = [row(f'H{i}', 140, 100 + i) for i in range(8)] + [row('T', 155, 101, 'Triple, 100 Kills')]
    top, rest = G.pick(runs)
    assert top[0][1] == 'T' and len(top) == 5 and names(rest) == ['H3', 'H2', 'H1', 'H0']
    assert G.also(rest, cap=2) == ['H3 140/103', 'H2 140/102', 'and 2 more']


def test_same_player_twice_only_for_a_milestone():
    runs = [row('A', 210, 90), row('A', 140, 105), row('A', 150, 70), row('B', 101, 40)]
    top, rest = G.pick(runs)
    assert [(r[1], r[7]) for r in top] == [('A', '210'), ('A', '140'), ('B', '101')] and rest == []


def test_last_story_is_kept_for_something_different():
    runs = [row(f'P{i}', 180 - i, 80) for i in range(8)] + [row('Uphill', 105, 45, 'Brutal')]
    top, _ = G.pick(runs)
    assert 'Uphill' in names(top) and names(top)[:4] == [f'P{i}' for i in range(4)]
    assert 'Uphill' not in names(G.pick([row(f'H{i}', 140, 101) for i in range(6)] + runs)[0])
    assert G.pick([row('X', 300, 200, 'Unlisted'), row('Y', 300, 200, 'Resubmit')]) == ([], [])


def test_wording():
    st = G.write_up([row('Arod927 Devolved \U0001f921', 150, 101, '100 Kills', vip='Yes'), row('B', 120, 50)])
    assert st[0]['headline'] == "Arod927 Devolved piles up 101 kills with the Maul"
    assert st[0]['stats'].endswith('Falmire/Agatha · VIP') and 'VIP' not in st[1]['stats']


CHAT = [('01:00', 'Ser Ligma', "I'm watching Spiderman 3 so I can't", 2), ('01:02', 'DC \U0001f43b', 'it is a good film', 0)]


def talk(items=(), quote=None):
    return G.parse_talk('```json\n' + json.dumps({'items': list(items), 'quote': quote}) + '\n```', CHAT)


def item(**kw):
    return {'headline': 'Film beats duty', 'body': 'Ser Ligma stayed in.', 'people': ['Ser Ligma'], **kw}


def test_chat_items_must_be_about_people_who_spoke():
    out = talk([item(), item(people=['Nobody']), item(people=[]), item(body='He is a retard.'),
                item(people=['DC']), item(body='See http://x.y'), 'junk'])
    assert [i['headline'] for i in out['items']] == ['Film beats duty'] * 2


def test_quotes_must_be_real():
    assert talk(quote={'who': 'Ser Ligma', 'text': "I\u2019m watching Spiderman 3"})['quote']['who'] == 'Ser Ligma'
    assert talk([item()], {'who': 'DC', 'text': "I'm watching Spiderman 3"})['quote'] is None      # wrong person
    assert talk([item()], {'who': 'Ser Ligma', 'text': 'I hate this lounge'})['quote'] is None     # invented
    for bad in ('', 'no json', '{broken', '[]', '{"items": 3}'):
        assert G.parse_talk(bad, CHAT) is None


def test_transcript_cleans_and_caps():
    t = G.transcript(CHAT + [('01:03', 'A', '/standings', 0), ('01:04', 'A', '<:lol:123> https://x.y/z', 0)])
    assert t.splitlines()[0].endswith("so I can't (2 reactions)") and t.endswith('A: :lol: (link)') and 'standings' not in t
    busy = [('01:00', 'A', f'message {i} ' + 'x' * 80, 5 if i == 700 else 0) for i in range(1000)]
    out = G.transcript(busy, cap=20000)
    assert len(out) <= 20000 and 'message 700 ' in out and 'message 99' in out


def test_goes_out_once_an_evening():
    now = datetime(2026, 12, 27, 20, 35)
    assert G.due(now, None) and G.due(now, now - timedelta(days=1))
    assert not G.due(now, now - timedelta(minutes=3)) and not G.due(now.replace(hour=20, minute=20), None)
    assert G.due(now.replace(hour=23), now - timedelta(hours=26))        # late after a restart
    assert not G.due(datetime(2026, 12, 28, 9), datetime(2026, 12, 26, 20, 30))  # waits for the evening


def test_pages_fit_what_discord_shows():
    import io
    import pytest
    pytest.importorskip('matplotlib')
    Image = pytest.importorskip('PIL.Image')
    from utils.charts import render_gazette
    many = G.write_up([row('N' * 32, 150, 101, '100 Kills, Brutal, Flawless')] * 5)
    item_ = {'headline': 'word ' * 18, 'body': 'some words ' * 20}
    full = {'items': [item_] * 3, 'quote': {'who': 'X', 'text': 'q ' * 70}}
    for st, talk_, pages in ((many, full, 2), (many[:1], None, 1), ([], full, 1), (many[:2], {'items': [], 'quote': full['quote']}, 2)):
        out = render_gazette('DECEMBER 27, 2026', st, ['HKG L𝔼GIΘℕ 140/100'] * 10 if st else [], talk_)
        assert len(out) == pages == len(G.as_text(st, [], talk_))
        for png in out:
            w, h = Image.open(io.BytesIO(png)).size
            assert w == 1650 and h <= 1050


def firsts(players, boards=6):
    names = ['Messer', 'Maul', 'Highland Sword', 'Two-Handed Hammer', "Executioner's Axe", 'War Club', 'Halberd', 'Glaive']
    return [{'name': f'Player Number {i}', 'count': boards * 2, 'boards': [f'{n} 160 TD, 90 K' for n in names[:boards]]}
            for i in range(players)]


def test_number_ones_come_from_todays_runs():
    day = [row('DC', 160, 90), row('Arod', 140, 80)]
    day[0][12], day[1][12] = 'L1', 'L2'
    board = [['Messer', 'DC', '1', '160', 'L1', ''], ['Messer', 'Old', '3', '160', 'L0', ''],   # a tie: the first row leads
             ['Messer Kills', 'DC', '1', '90', 'L1', ''], ['Maul', 'Old', '3', '170', 'L0', ''],
             ['Maul', 'Arod', '2', '140', 'L2', ''], ['Score', 'Arod', '2', '21500', 'L2', ''],
             ['The Hundred Handed', 'DC', '1', '9', 'L1', '']]
    out = G.number_ones(board, day, {'Falmire - Agatha': ('DC', 90, 'L1', '1'), 'Falmire - Tenosia': ('Old', 99, 'L0', '3')})
    assert [(p['name'], p['count'], p['boards']) for p in out] == [
        ('DC', 3, ['Messer 160 TD, 90 K', 'Falmire/Agatha 90 K']), ('Arod', 1, ['Score 21,500 pts'])]
    assert G.number_ones(board, []) == []
    head, lead, rest, more = G.number_ones_page(out)
    assert head == 'DC takes 3 number ones' and rest == [('Arod', 'Score 21,500 pts')] and not more


def test_number_ones_page_fits_a_reset_day():
    import io
    import pytest
    pytest.importorskip('matplotlib')
    Image = pytest.importorskip('PIL.Image')
    from utils.charts import render_gazette
    story, chat_ = G.write_up([row('DC', 150, 101)]), {'items': [{'headline': 'a', 'body': 'b'}], 'quote': None}
    for people in (firsts(1, 1), firsts(4), firsts(40, 8)):
        for st, tk in ((story, chat_), (story, None), ([], None)):
            out = render_gazette('JANUARY 1, 2027', st, [], tk, people)
            assert len(out) == 1 + bool(st) + bool(tk) == len(G.as_text(st, [], tk, people))
            assert all(Image.open(io.BytesIO(p)).size[1] <= 1050 for p in out)
