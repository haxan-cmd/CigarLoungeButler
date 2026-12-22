"""Pure rules behind /reset_boards (utils/board_reset.py)."""
from utils.board_reset import alltime_rows, resets, runs_since


def run(ts, feats="", link="l"):
    r = [""] * 13
    r[0], r[11], r[12] = ts, feats, link
    return r


def test_only_placement_boards_reset():
    for b in ("Messer", "Messer Kills", "Falmire - Agatha", "Score"):
        assert resets(b), b
    for b in ("100 Kills", "200 Takedowns", "Triple", "Flawless", "TUFF", "Kill Gap", "Mallet",
              "Knife", "Healing Horn", "Pacifist", "Hybrid", "The Hundred Handed", "", None):
        assert not resets(b), b


def test_never_reset_means_every_run_counts():
    subs = [run("2026-01-01 00:00:00", "Resubmit")]
    assert runs_since(subs, None) is subs


def test_runs_since_a_reset():
    subs = [run("2026-12-31 23:59:59", link="old"), run("2027-01-01 00:00:00", link="new"),
            run("2027-01-02 00:00:00", "100 Kills, Resubmit", link="re")]
    assert [r[12] for r in runs_since(subs, "2027-01-01 00:00:00")] == ["new"]


def test_alltime_keeps_each_players_best_and_drops_unlisted():
    old = [["Messer", "A", "1", "200", "a", "Messer"], ["Messer", "B", "", "190", "b", "Messer"],
           ["Messer", "C", "3", "999", "cheat", "Messer"]]
    new = [["Messer", "A", "1", "150", "c", "Messer"], ["Messer", "b", "", "195", "d", "Messer"],
           ["100 Kills", "A", "1", "110", "x", "Messer"], ["100 Kills", "A", "1", "105", "y", "Messer"]]
    got = alltime_rows(new, old, [run("2026-05-01 00:00:00", "Unlisted", "cheat")])
    assert sorted((r[0], r[3]) for r in got) == [
        ("100 Kills", "105"), ("100 Kills", "110"), ("Messer", "195"), ("Messer", "200")]
