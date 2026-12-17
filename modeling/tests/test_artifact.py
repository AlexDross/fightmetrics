"""Artifact runtime, train/serve skew and parity-fixture tests.

    python3 -m unittest discover -s modeling/tests
"""

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from modeling.artifact import (  # noqa: E402
    finalize, predict, profile_record, record_for, record_from_row, required_bases, validate,
    vectorize,
)
from modeling.build_feature_store import build_store  # noqa: E402
from modeling.pit_dataset import build_dataset, load_profiles, load_sources  # noqa: E402

import parity_fixture  # noqa: E402
from test_pit_dataset import write_fixture  # noqa: E402

# Every kind of base: dated, recency-weighted, career totals, shrunk rates.
SKEW_ARTIFACT = finalize({
    "version": "skew_probe", "kind": "logistic",
    "features": [
        {"name": "age", "base": "age", "scale": 4.0},
        {"name": "layoff", "base": "days_since_last", "scale": 200.0, "fill": 180.0},
        {"name": "tenure", "base": "days_since_first", "transform": "log1p", "scale": 1.0},
        {"name": "height", "base": "height_in", "scale": 3.0},
        {"name": "slpm_rw", "base": "slpm_rw", "scale": 1.5},
        {"name": "sig_def", "base": "sig_def", "scale": 0.05, "fill": 0.55,
         "shrink": {"weight_base": "minutes", "k": 30.0, "prior": 0.55}},
        {"name": "win_rate_rw", "base": "win_rate_rw", "scale": 0.3, "fill": 0.5},
        {"name": "fights_2y", "base": "fights_2y", "scale": 1.0},
        {"name": "ko_losses_2y", "base": "ko_losses_2y", "scale": 1.0},
        {"name": "opp_elo", "base": "opp_elo_last5", "scale": 50.0, "fill": 1500.0},
        {"name": "elo", "base": "elo_basic", "scale": 60.0},
        {"name": "wins", "base": "wins", "transform": "log1p", "scale": 1.0},
    ],
    "logistic": {"coef": [-0.3, -0.1, 0.1, 0.05, 0.1, 0.1, 0.1, 0.05, -0.05, 0.1, 0.2, 0.05]},
})


def same(x, y):
    return x == y or (isinstance(x, float) and isinstance(y, float) and math.isnan(x) and math.isnan(y))


class RuntimeTests(unittest.TestCase):
    def test_hand_edit_is_rejected(self):
        art = copy.deepcopy(parity_fixture.LOGISTIC)
        validate(art)
        art["logistic"]["coef"][0] = 9.9
        with self.assertRaises(ValueError):
            validate(art)

    def test_symmetry(self):
        recs = parity_fixture.RECORDS
        for art in (parity_fixture.LOGISTIC, parity_fixture.GBDT):
            p1 = predict(art, recs["veteran"], recs["prospect"], "2027-01-17")["p_a"]
            p2 = predict(art, recs["prospect"], recs["veteran"], "2027-01-17")["p_a"]
            self.assertAlmostEqual(p1 + p2, 1.0, places=14)
            self.assertAlmostEqual(
                predict(art, recs["veteran"], recs["veteran"], "2027-01-17")["p_a"], 0.5, places=14)

    def test_required_bases_include_shrink_weight(self):
        self.assertIn("minutes", required_bases(parity_fixture.LOGISTIC))

    def test_committed_parity_fixture_is_current(self):
        committed = parity_fixture.FIXTURE.read_text()
        self.assertEqual(committed, parity_fixture.render(),
                         "run: python3 modeling/tests/parity_fixture.py --write")


class SkewTests(unittest.TestCase):
    """The feature store (live path) must give a bout on date D exactly the
    features the training row for that bout has."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        write_fixture(cls.tmp.name)
        cls.bouts, _ = load_sources(cls.tmp.name, aliases={})
        cls.profiles, cls.amb = load_profiles(cls.tmp.name, aliases={})
        cls.df = build_dataset(cls.bouts, cls.profiles, cls.amb)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_store_matches_training_rows(self):
        checked = 0
        for row in self.df.to_dict("records"):
            store = build_store(self.bouts, self.profiles, SKEW_ARTIFACT, row["date"])
            rec = lambda n: record_for(store, n, profile_record(self.profiles.get(n)))[0]  # noqa: E731
            live = vectorize(SKEW_ARTIFACT, rec(row["a_name"]), rec(row["b_name"]), row["date"])
            train = vectorize(SKEW_ARTIFACT, record_from_row(row, "a"), record_from_row(row, "b"), row["date"])
            for name, x, y in zip([f["name"] for f in SKEW_ARTIFACT["features"]], live, train):
                self.assertTrue(same(x, y), f"{row['date']} {name}: store {x} != training {y}")
            checked += 1
        self.assertEqual(checked, len(self.df))

    def test_store_has_debut_template_and_hash(self):
        store = build_store(self.bouts, self.profiles, SKEW_ARTIFACT, "2030-01-01")
        self.assertEqual(store["debut"]["ufc_fights"], 0)
        self.assertIsNone(store["debut"]["slpm_rw"])
        self.assertEqual(store["artifactHash"], SKEW_ARTIFACT["hash"])
        json.dumps(store, allow_nan=False)  # must be strict JSON
        self.assertNotIn("age", store["bases"])  # recomputed from dob at event date

    def test_known_veteran_missing_from_store_is_not_a_debut(self):
        store = build_store(self.bouts, self.profiles, SKEW_ARTIFACT, "2030-01-01")
        self.assertEqual(record_for(store, "Not In Feed", None, known_ufc_fights=5), (None, "missing"))
        self.assertEqual(record_for(store, "Not In Feed", None)[1], "debut")


if __name__ == "__main__":
    unittest.main()
