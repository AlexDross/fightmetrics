"""Generate the Python->JS parity fixture.

    python3 modeling/tests/parity_fixture.py --write

Writes src/domain/modelV3/__tests__/fixtures/parity.json: two synthetic
artifacts (logistic and gbdt) exercising every runtime step, a set of fighter
records (including missing values and a debut), matchups, and the probabilities
modeling/artifact.py computes for them. The Vitest suite replays it through
src/domain/modelV3 and requires agreement to 1e-12. test_artifact.py fails if
the committed fixture is stale.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from modeling.artifact import finalize, predict  # noqa: E402

FIXTURE = ROOT / "src" / "domain" / "modelV3" / "__tests__" / "fixtures" / "parity.json"

FEATURES = [
    {"name": "age_diff", "base": "age", "scale": 4.7, "clip": 3.0, "fill": 0.0},
    {"name": "layoff_diff", "base": "days_since_last", "scale": 210.0, "clip": 3.0, "fill": 180.0},
    {"name": "tenure_diff", "base": "days_since_first", "transform": "log1p", "scale": 1.3, "fill": 0.0},
    {"name": "reach_diff", "base": "reach_in", "scale": 3.6, "fill": 0.0},
    {"name": "str_diff", "base": "str_diff_pm", "scale": 1.8, "clip": 3.0, "fill": 0.0,
     "shrink": {"weight_base": "minutes", "k": 45.0, "prior": 0.0}},
    {"name": "sig_def_diff", "base": "sig_def", "scale": 0.06, "clip": 3.0, "fill": 0.55,
     "shrink": {"weight_base": "minutes", "k": 30.0, "prior": 0.55}},
    {"name": "td_diff", "base": "td_per15", "transform": "log1p", "scale": 0.6, "fill": 0.0},
    {"name": "fights_diff", "base": "ufc_fights", "transform": "log1p", "scale": 0.9, "center": 0.0},
    {"name": "elo_diff", "base": "elo_basic", "scale": 85.0, "clip": 4.0, "fill": 1500.0},
]

LOGISTIC = finalize({
    "version": "parity_logistic", "kind": "logistic", "features": FEATURES,
    "logistic": {"coef": [-0.31, -0.05, 0.12, 0.07, 0.21, 0.09, 0.11, 0.04, 0.17], "intercept": 0.0},
    "calibration": {"type": "logit_scale", "a": 0.93},
    "market": {"w_market": 1.08, "w_model": 0.11},
})

GBDT = finalize({
    "version": "parity_gbdt", "kind": "gbdt", "features": FEATURES,
    "gbdt": {"base_margin": 0.0, "trees": [
        [{"f": 0, "t": -0.4, "l": 1, "r": 2}, {"v": 0.21}, {"f": 4, "t": 0.15, "l": 3, "r": 4},
         {"v": -0.08}, {"v": -0.02}],
        [{"f": 8, "t": 0.0, "l": 1, "r": 2}, {"v": -0.06}, {"v": 0.07}],
        [{"f": 1, "t": 1.2, "l": 1, "r": 2}, {"f": 6, "t": -0.3, "l": 3, "r": 4}, {"v": -0.04},
         {"v": -0.03}, {"v": 0.025}],
    ]},
})

RECORDS = {
    "veteran": {"dob": "1988-03-14", "last_fight_date": "2026-06-20", "first_fight_date": "2014-02-01",
                "reach_in": 74.0, "str_diff_pm": 1.12, "sig_def": 0.58, "td_per15": 1.7,
                "ufc_fights": 19, "minutes": 211.4, "elo_basic": 1612.3},
    "prospect": {"dob": "1999-11-02", "last_fight_date": "2026-09-13", "first_fight_date": "2025-08-02",
                 "reach_in": 71.0, "str_diff_pm": 2.9, "sig_def": 0.66, "td_per15": 3.2,
                 "ufc_fights": 2, "minutes": 18.25, "elo_basic": 1531.0},
    "no_stats": {"dob": None, "last_fight_date": "2025-01-11", "first_fight_date": "2023-05-06",
                 "reach_in": None, "str_diff_pm": None, "sig_def": None, "td_per15": None,
                 "ufc_fights": 3, "minutes": 0.0, "elo_basic": None},
    "debut": {"dob": "2001-07-30", "last_fight_date": None, "first_fight_date": None,
              "reach_in": 76.0, "str_diff_pm": None, "sig_def": None, "td_per15": None,
              "ufc_fights": 0, "minutes": 0.0, "elo_basic": 1500.0},
    "layoff": {"dob": "1991-01-01", "last_fight_date": "2023-02-18", "first_fight_date": "2016-04-16",
               "reach_in": 79.5, "str_diff_pm": -0.85, "sig_def": 0.49, "td_per15": 0.0,
               "ufc_fights": 11, "minutes": 140.0, "elo_basic": 1468.9},
}

MATCHUPS = [
    ("veteran", "prospect", "2027-01-17", 0.61),
    ("prospect", "veteran", "2027-01-17", 0.39),
    ("no_stats", "debut", "2027-01-17", None),
    ("layoff", "veteran", "2027-03-07", 0.28),
    ("debut", "layoff", "2028-02-29", 0.5),
    ("veteran", "veteran", "2027-01-17", 0.5),
]


def build():
    cases = []
    for art_name, art in (("logistic", LOGISTIC), ("gbdt", GBDT)):
        for a, b, d, mkt in MATCHUPS:
            r = predict(art, RECORDS[a], RECORDS[b], d, mkt)
            cases.append({"artifact": art_name, "a": a, "b": b, "eventDate": d, "marketPA": mkt,
                          "expected": {"pA": r["p_a"], "features": r["features"],
                                       "pAMarket": r.get("p_a_market"),
                                       "contributions": r.get("contributions")}})
    return {"artifacts": {"logistic": LOGISTIC, "gbdt": GBDT}, "records": RECORDS, "cases": cases}


def render():
    return json.dumps(build(), indent=1, sort_keys=True, allow_nan=False) + "\n"


if __name__ == "__main__":
    if "--write" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(render())
        print(f"wrote {FIXTURE.relative_to(ROOT)}")
    else:
        print(render())
