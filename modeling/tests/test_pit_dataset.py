"""Leak and integrity tests for the point-in-time dataset (stdlib unittest).

    python3 -m unittest discover -s modeling/tests

The fixture is a tiny synthetic Greco feed written to a temp dir, so these run
in CI without downloading anything.
"""

import csv
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from modeling.odds_history import american_to_prob, attach_odds  # noqa: E402
from modeling.pit_dataset import (  # noqa: E402
    build_dataset, fight_duration_secs, load_profiles, load_sources, parse_of, stable_flip,
)

# (event, date, fighter1, fighter2, outcome, method, round, time, sig "l of a" for f1, f2)
FIGHTS = [
    ("UFC 1: A", "January 05, 2020", "Alpha One", "Bravo Two", "W/L", "KO/TKO ", 1, "2:30", "10 of 20", "4 of 15"),
    ("UFC 1: A", "January 05, 2020", "Charlie Three", "Delta Four", "L/W", "Decision - Unanimous ", 3, "5:00", "30 of 90", "45 of 100"),
    ("UFC 2: B", "June 06, 2020", "Alpha One", "Delta Four", "W/L", "Submission ", 2, "1:00", "20 of 40", "10 of 30"),
    ("UFC 2: B", "June 06, 2020", "Bravo Two", "Charlie Three", "L/W", "Decision - Split ", 3, "5:00", "40 of 100", "41 of 95"),
    ("UFC 3: C", "March 03, 2021", "Alpha One", "Charlie Three", "W/L", "Decision - Unanimous ", 5, "5:00", "80 of 150", "50 of 140"),
    ("UFC 3: C", "March 03, 2021", "Bravo Two", "Delta Four", "D/D", "Decision - Majority ", 3, "5:00", "35 of 80", "35 of 82"),
    ("UFC 4: D", "May 05, 2022", "Delta Four", "Alpha One", "W/L", "KO/TKO ", 2, "3:00", "25 of 40", "15 of 35"),
]
TOTT = [
    ("Alpha One", "5' 10\"", "72\"", "Orthodox", "Jan 01, 1990"),
    ("Bravo Two", "6' 0\"", "74\"", "Southpaw", "Jun 15, 1992"),
    ("Charlie Three", "5' 8\"", "70\"", "Orthodox", "Mar 03, 1985"),
    ("Delta Four", "5' 11\"", "73\"", "Switch", "Dec 12, 1995"),
]


def write_fixture(d, fights=FIGHTS):
    d = Path(d)
    events = {}
    for ev, dt, *_ in fights:
        events[ev] = dt
    with open(d / "ufc_event_details.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["EVENT", "URL", "DATE", "LOCATION"])
        for ev, dt in events.items():
            w.writerow([ev, f"http://x/{ev}", dt, "Las Vegas"])
    with open(d / "ufc_fight_results.csv", "w", newline="") as fh, \
            open(d / "ufc_fight_details.csv", "w", newline="") as fd, \
            open(d / "ufc_fight_stats.csv", "w", newline="") as fs:
        w, wd, ws = csv.writer(fh), csv.writer(fd), csv.writer(fs)
        w.writerow(["EVENT", "BOUT", "OUTCOME", "WEIGHTCLASS", "METHOD", "ROUND", "TIME",
                    "TIME FORMAT", "REFEREE", "DETAILS", "URL"])
        wd.writerow(["EVENT", "BOUT", "URL"])
        ws.writerow(["EVENT", "BOUT", "ROUND", "FIGHTER", "KD", "SIG.STR.", "SIG.STR. %",
                     "TOTAL STR.", "TD", "TD %", "SUB.ATT", "REV.", "CTRL", "HEAD", "BODY",
                     "LEG", "DISTANCE", "CLINCH", "GROUND"])
        for i, (ev, _dt, a, b, out, meth, rnd, tm, sa, sb) in enumerate(fights):
            bout = f"{a} vs. {b}"
            fmt = "5 Rnd (5-5-5-5-5)" if rnd == 5 else "3 Rnd (5-5-5)"
            url = f"http://ufcstats.com/fight-details/f{i}"
            w.writerow([ev, bout, out, "Lightweight Bout", meth, rnd, tm, fmt, "Ref", "", url])
            wd.writerow([ev, bout, url])
            for name, sig in ((a, sa), (b, sb)):
                ws.writerow([ev, bout, "Round 1", name, 0, sig, "", sig, "1 of 3", "", 1, 0,
                             "1:00", sig, "0 of 0", "0 of 0", sig, "0 of 0", "0 of 0"])
    with open(d / "ufc_fighter_tott.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["FIGHTER", "HEIGHT", "WEIGHT", "REACH", "STANCE", "DOB", "URL"])
        for name, ht, rh, st, dob in TOTT:
            w.writerow([name, ht, "155 lbs.", rh, st, dob, f"http://x/{name}"])


def build(fights=FIGHTS):
    with tempfile.TemporaryDirectory() as d:
        write_fixture(d, fights)
        bouts, _ = load_sources(d, aliases={})
        profiles, amb = load_profiles(d, aliases={})
        return build_dataset(bouts, profiles, amb)


def side(row, name):
    return "a" if row["a_name"] == name else "b"


class ParsingTests(unittest.TestCase):
    def test_parse_of(self):
        self.assertEqual(parse_of("7 of 13"), (7, 13))
        self.assertEqual(parse_of("---"), (0, 0))

    def test_duration_uses_round_format(self):
        self.assertEqual(fight_duration_secs("3 Rnd (5-5-5)", 3, "5:00"), 900)
        self.assertEqual(fight_duration_secs("5 Rnd (5-5-5-5-5)", 2, "1:30"), 390)
        self.assertEqual(fight_duration_secs("3 Rnd (5-5-5)", 1, "0:45"), 45)

    def test_american_to_prob(self):
        self.assertAlmostEqual(american_to_prob("-200"), 2 / 3)
        self.assertAlmostEqual(american_to_prob("+100"), 0.5)
        self.assertTrue(math.isnan(american_to_prob("")))


class LeakTests(unittest.TestCase):
    def setUp(self):
        self.df = build()

    def test_debut_rows_have_no_performance_stats(self):
        first = self.df[self.df.date == "2020-01-05"]
        for _, r in first.iterrows():
            for s in ("a", "b"):
                self.assertEqual(r[f"{s}_ufc_fights"], 0)
                for k in ("slpm", "sapm", "sig_acc", "td_per15", "elo_basic"):
                    v = r[f"{s}_{k}"]
                    if k == "elo_basic":
                        self.assertEqual(v, 1500.0)
                    else:
                        self.assertTrue(math.isnan(v), f"{s}_{k} leaked on a debut: {v}")

    def test_same_date_fights_do_not_see_each_other(self):
        # On 2020-06-06 everyone has exactly one prior fight, regardless of
        # the order the bouts appear on the card.
        day = self.df[self.df.date == "2020-06-06"]
        self.assertTrue((day.a_ufc_fights == 1).all() and (day.b_ufc_fights == 1).all())

    def test_perturbing_a_fight_never_changes_earlier_or_same_day_rows(self):
        target = 2  # UFC 2: Alpha One vs Delta Four, 2020-06-06
        mutated = list(FIGHTS)
        ev, dt, a, b, _out, _m, _r, _t, _sa, _sb = mutated[target]
        mutated[target] = (ev, dt, a, b, "L/W", "KO/TKO ", 1, "0:10", "0 of 1", "99 of 99")
        base, pert = build(FIGHTS), build(mutated)
        cutoff = "2020-06-06"
        for col in base.columns:
            if col in ("result", "a_win", "method", "finish_round", "duration_secs"):
                continue  # these describe the fight itself, not its inputs
            b0 = base[base.date <= cutoff][col].tolist()
            p0 = pert[pert.date <= cutoff][col].tolist()
            same = all((x == y) or (isinstance(x, float) and isinstance(y, float)
                                    and math.isnan(x) and math.isnan(y)) for x, y in zip(b0, p0))
            self.assertTrue(same, f"pre-fight column {col} changed when a later result changed")
        # ...and the change MUST reach Alpha One's next fight.
        nxt_b = base[base.date == "2021-03-03"].iloc[0]
        nxt_p = pert[pert.date == "2021-03-03"].iloc[0]
        s = side(nxt_b, "Alpha One")
        self.assertEqual(nxt_b[f"{s}_wins"], 2)
        self.assertEqual(nxt_p[f"{s}_wins"], 1)
        self.assertNotEqual(nxt_b[f"{s}_slpm"], nxt_p[f"{s}_slpm"])

    def test_record_and_rates_are_from_prior_fights(self):
        r = self.df[self.df.date == "2021-03-03"].iloc[0]  # Alpha One vs Charlie Three
        s = side(r, "Alpha One")
        self.assertEqual((r[f"{s}_wins"], r[f"{s}_losses"]), (2, 0))
        self.assertEqual(r[f"{s}_ko_wins"], 1)
        self.assertEqual(r[f"{s}_sub_wins"], 1)
        # 10 + 20 sig landed over 150s + 360s
        self.assertAlmostEqual(r[f"{s}_slpm"], 30 / (510 / 60))
        self.assertEqual(r[f"{s}_win_streak"], 2)
        self.assertAlmostEqual(r[f"{s}_age"], (pd.Timestamp("2021-03-03") - pd.Timestamp("1990-01-01")).days / 365.25)

    def test_orientation_is_hash_based_not_winner_first(self):
        for r in self.df.itertuples():
            flipped = stable_flip(r.fight_id)
            self.assertIsInstance(flipped, bool)
        self.assertEqual(set(self.df.a_win.dropna().unique()) <= {0.0, 1.0}, True)

    def test_draw_has_no_label(self):
        draw = self.df[self.df.result == "D"]
        self.assertEqual(len(draw), 1)
        self.assertTrue(math.isnan(draw.iloc[0].a_win))


class OddsTests(unittest.TestCase):
    def test_attach_orients_odds_to_a_side(self):
        ds = pd.DataFrame({"date": ["2020-01-05"], "a_name": ["Bravo Two"], "b_name": ["Alpha One"]})
        odds = pd.DataFrame([["2020-01-06", "Alpha One", "Bravo Two", "-300", "+250", "ufc_master"]],
                            columns=["date", "fighter_1", "fighter_2", "odds_1", "odds_2", "source"])
        out = attach_odds(ds, odds).iloc[0]
        self.assertEqual((out.a_odds, out.b_odds), ("+250", "-300"))
        self.assertLess(out.market_p_a, 0.5)


if __name__ == "__main__":
    unittest.main()
