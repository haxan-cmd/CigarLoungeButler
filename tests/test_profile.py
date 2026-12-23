"""Tests for utils/profile.py — the web player profile aggregations."""
from utils.aggregates import Identity
from utils import profile as P


def row(ts, name, did, weapon='Messer', td=100, k=50, d=10, mp='Falmire', fac='Agatha',
        feats='', ks='', link='', sub='Raider', score=''):
    r = [''] * 27
    r[0], r[1], r[2], r[3], r[4], r[5], r[6] = ts, name, did, weapon, sub, mp, fac
    r[7], r[8], r[9], r[10], r[11], r[12] = str(td), str(k), str(d), 'No', feats, link
    r[20], r[24] = ks, score
    return r


IDENT = Identity([['1', 'Alpha'], ['2', 'Bravo']], {'alpha': '1', 'alphaign': '1', 'bravo': '2'})


def test_own_rows_collapses_ign_variant_and_drops_excluded():
    subs = [row('2026-01-02', 'Alpha', '1'),
            row('2026-01-01', 'AlphaIGN', ''),           # IGN, blank id -> same player
            row('2026-01-03', 'Alpha', '1', feats='Resubmit'),
            row('2026-01-04', 'Alpha', '1', feats='Unlisted'),
            row('2026-01-05', 'Bravo', '2')]
    rs = P.own_rows(subs, '1', IDENT)
    assert [r[0] for r in rs] == ['2026-01-01', '2026-01-02']   # oldest first


def test_career_stats_averages():
    rs = [row('a', 'Alpha', '1', td=100, k=40, d=10, ks='20'),
          row('b', 'Alpha', '1', td=200, k=60, d=0, ks='30')]
    st = P.career_stats(rs)
    assert st['games'] == 2
    assert st['avg_td'] == 150 and st['avg_kills'] == 50
    assert st['kd'] == 10.0                        # 100 kills / 10 deaths
    assert st['kill_share'] == 25.0
    assert st['lethality'] == round(100 / 300 * 100, 1)


def test_career_stats_empty():
    st = P.career_stats([])
    assert st['games'] == 0 and st['avg_td'] is None


def test_percentiles_rank_and_min_games():
    subs = []
    for i in range(5):
        subs.append(row(f'2026-01-0{i+1}', 'Alpha', '1', td=150))
        subs.append(row(f'2026-01-0{i+1}', 'Bravo', '2', td=100))
    subs.append(row('2026-02-01', 'Charlie', '', td=999))   # only 1 game -> not in pool
    pc = P.lounge_percentiles(subs, '1', IDENT, min_games=5)
    assert pc['avg_td']['rank'] == 1 and pc['avg_td']['of'] == 2
    assert pc['avg_td']['top_pct'] == 50
    pb = P.lounge_percentiles(subs, '2', IDENT, min_games=5)
    assert pb['avg_td']['rank'] == 2 and pb['avg_td']['top_pct'] == 100
    assert P.lounge_percentiles(subs, 'charlie', IDENT, min_games=5)['avg_td'] is None


def test_map_records_best_per_map_faction():
    rs = [row('a', 'Alpha', '1', td=120, k=30, link='L1'),
          row('b', 'Alpha', '1', td=90, k=70, link='L2'),
          row('c', 'Alpha', '1', mp='Lionspire', fac='Mason', td=50, k=5)]
    recs = P.map_records(rs)
    fal = recs[0]
    assert (fal['map'], fal['faction'], fal['runs']) == ('Falmire', 'Agatha', 2)
    assert fal['best_td'] == 120 and fal['best_td_link'] == 'L1'
    assert fal['best_kills'] == 70 and fal['best_kills_link'] == 'L2'


def test_weapon_usage_sorted_by_runs():
    rs = [row('a', 'A', '1', weapon='Maul'), row('b', 'A', '1', weapon='Messer'),
          row('c', 'A', '1', weapon='Messer', td=180)]
    wu = P.weapon_usage(rs)
    assert wu[0]['weapon'] == 'Messer' and wu[0]['runs'] == 2 and wu[0]['best_td'] == 180


def test_recent_form_newest_first_with_tilt():
    rs = [row(f'2026-01-{i:02d}', 'A', '1', td=i) for i in range(1, 21)]
    rs[-1][11] = 'Uphill, Outmatched'
    rf = P.recent_form(rs, 15)
    assert len(rf) == 15 and rf[0]['td'] == 20 and rf[-1]['td'] == 6
    assert rf[0]['tilt'] == 'Outmatched'


def test_activity_streak():
    rs = [row('2026-03-01 10:00:00', 'A', '1'), row('2026-03-02 11:00:00', 'A', '1'),
          row('2026-03-02 12:00:00', 'A', '1'), row('2026-03-03 09:00:00', 'A', '1'),
          row('2026-03-10 09:00:00', 'A', '1')]
    a = P.activity(rs)
    assert a['days']['2026-03-02'] == 2
    assert a['active_days'] == 4 and a['longest_streak'] == 3
    assert a['first'] == '2026-03-01' and a['last'] == '2026-03-10'


def test_activity_empty():
    assert P.activity([])['longest_streak'] == 0


def test_chivgamis_first_occurrence_only():
    subs = [row('2026-01-01', 'Bravo', '2', td=100, k=50, d=10),   # Bravo mints 100/50/10
            row('2026-01-02', 'Alpha', '1', td=100, k=50, d=10),   # repeat, not a mint
            row('2026-01-03', 'Alpha', '1', td=101, k=50, d=10),   # Alpha mints
            row('2026-01-00', 'Alpha', '1', td=7, k=7, d=7, feats='Resubmit')]  # excluded
    mine = P.player_chivgamis(subs, '1', IDENT)
    assert [(c['td'], c['k'], c['d']) for c in mine] == [(101, 50, 10)]


def test_score_and_team_top_only_count_runs_that_have_them():
    rs = [row(str(i), 'Alpha', '1', td=100, score='10000') for i in range(4)] + [row('9', 'Alpha', '1')]
    rs[0][22], rs[1][22], rs[2][22] = '90', '100', '110'      # led, tied, beaten
    st = P.career_stats(rs)
    assert (st['avg_score'], st['score_runs']) == (10000, 4)
    assert (st['team_topped'], st['team_runs'], st['team_top']) == (1, 3, 33.3)
    assert (st['total_td'], st['total_kills']) == (500, 250)
    # 5 runs but only 4 with a score: shown, not ranked. Nor does it count for others.
    other = [row(str(i), 'Bravo', '2', score='9000') for i in range(5)]
    assert P.lounge_percentiles(rs + other, '1', IDENT, min_games=5)['avg_score'] is None
    assert P.lounge_percentiles(rs + other, '2', IDENT, min_games=5)['avg_score']['of'] == 1


def test_weapon_vs_everyone_else():
    mine = [row(str(i), 'Alpha', '1', td=130) for i in range(5)]
    others = [row(str(i), 'Bravo', '2', td=120) for i in range(10)]
    junk = [row('x', 'Bravo', '2', td=999, feats='Resubmit')]
    tot = P.lounge_weapon_totals(mine + others + junk)
    assert P.weapon_usage(mine, tot)[0]['vs_lounge'] == 10.0          # own runs left out
    assert P.weapon_usage(mine[:4], tot)[0]['vs_lounge'] is None
    assert P.weapon_usage(mine, P.lounge_weapon_totals(mine))[0]['vs_lounge'] is None


def test_side_split_and_best_score():
    att = [row(str(i), 'A', '1', mp='Falmire', fac='Agatha', td=110) for i in range(5)]
    dfd = [row(str(i), 'A', '1', mp='Falmire', fac='Mason', td=90, score='7', link='L') for i in range(5)]
    s = P.side_split(att + dfd)
    assert {k: v['avg_td'] for k, v in s.items()} == {'Attack': 110, 'Defense': 90}
    assert P.side_split(att + dfd[:4]) is None
    assert P.best_score(att + dfd) == {'value': 7, 'link': 'L'}
    assert P.best_score(att) is None and P.best_score([]) is None


def test_ranking_needs_enough_runs():
    few = [row(str(i), 'Alpha', '1', td=220) for i in range(P.RANK_MIN_RUNS - 1)]
    many = [row(str(i), 'Bravo', '2', td=120) for i in range(P.RANK_MIN_RUNS)]
    assert P.lounge_percentiles(few + many, '1', IDENT)['avg_td'] is None
    assert P.lounge_percentiles(few + many, '2', IDENT)['avg_td'] == {'value': 120, 'rank': 1, 'of': 1, 'top_pct': 100}


def test_website_ranking_uses_the_same_minimum():
    import pathlib, re
    page = (pathlib.Path(__file__).parent.parent / 'web' / 'lab.html').read_text(encoding='utf-8')
    assert int(re.search(r'const RK_MIN=(\d+)', page).group(1)) == P.RANK_MIN_RUNS


def test_name_links_sends_old_names_to_the_registered_player():
    players = [['1', 'Semen Demon'], ['2', 'Klein Main'], ['', 'NoId']]
    board = [['Mallet', 'Peon', '1'], ['Mallet', 'Squanto', ''], ['Mallet', 'Gone', '99'],
             ['Mallet', 'Klein', ''], ['Mallet', 'NoId', '1']]
    links = P.name_links(players, {'klein': '2'}, [], board)
    assert links['peon'] == 'Semen Demon'
    assert links['klein'] == 'Klein Main'          # no id on the row, known by in-game name
    assert links['noid'] == 'NoId'                 # a registry name is never re-pointed
    assert 'squanto' not in links and 'gone' not in links


def test_map_usage_compares_each_map_and_side_with_everyone_else():
    mine = ([row(str(i), 'Alpha', '1', td=130, k=60) for i in range(5)]                # Falmire Agatha
            + [row(str(i), 'Alpha', '1', fac='Mason', td=90, k=40) for i in range(3)])
    others = ([row(str(i), 'Bravo', '2', td=120, k=50) for i in range(10)]
              + [row(str(i), 'Bravo', '2', fac='Mason', td=80, k=30) for i in range(10)])
    junk = [row('x', 'Bravo', '2', td=999, feats='Resubmit'), row('y', 'Bravo', '2', mp='None')]
    m, = P.map_usage(mine, P.lounge_map_totals(mine + others + junk))
    assert (m['map'], m['runs'], m['avg_td'], m['vs_td'], m['vs_kills']) == ('Falmire', 8, 115, 15, 12.5)
    a, b = m['sides']
    assert (a['faction'], a['side'], a['runs'], a['vs_td'], a['vs_kills']) == ('Agatha', 'Attack', 5, 10, 10)
    assert b['runs'] == 3 and b['avg_td'] == 90 and b['vs_td'] is None                 # thin sample
    assert P.map_usage([], {}) == [] and P.map_usage(mine)[0]['vs_td'] is None


def test_vip_runs_count_in_totals_but_not_averages():
    def vip(*a, **k):
        r = row(*a, **k)
        r[10] = 'Yes'
        return r
    mine = [row(str(i), 'Alpha', '1', td=100, k=50) for i in range(20)] + [vip('v', 'Alpha', '1', td=300, k=200)]
    c = P.career_stats(mine)
    assert (c['games'], c['avg_td'], c['avg_kills'], c['total_td'], c['total_kills']) == (20, 100, 50, 2300, 1200)
    others = [row(str(i), 'Bravo', '2', td=110, k=50) for i in range(20)]
    boosted = [vip(str(i), 'Bravo', '2', td=400, k=300) for i in range(9)]
    subs = mine + others + boosted
    assert P.lounge_percentiles(subs, '1', IDENT)['avg_td']['rank'] == 2
    w = P.weapon_usage(mine, P.lounge_weapon_totals(subs))[0]
    assert (w['runs'], w['avg_td'], w['vs_lounge']) == (21, 100, -10)
    m = P.map_usage(mine, P.lounge_map_totals(subs))[0]
    assert (m['runs'], m['avg_td'], m['vs_td']) == (21, 100, -10)
    # someone with only VIP runs: totals and run counts, no averages
    solo = boosted[:3]
    assert P.career_stats(solo)['avg_td'] is None and P.career_stats(solo)['total_td'] == 1200
    m = P.map_usage(solo, {})[0]
    assert m['runs'] == 3 and m['avg_td'] is None and P.weapon_usage(solo, {})[0]['runs'] == 3
    # 20 runs to be ranked means 20 that count
    assert P.lounge_percentiles(mine[1:], '1', IDENT)['avg_td'] is None
