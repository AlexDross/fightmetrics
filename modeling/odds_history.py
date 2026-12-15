"""Historical moneyline odds for evaluation (never used as a training input
unless a model is explicitly labeled market-aware).

Sources, in priority order per fight:
  1. ledger_close  -- closing odds captured at grading (src/roiData.js `closing`)
  2. ledger_entry  -- odds saved when the fight was entered in the app
  3. ufc_master    -- R_odds/B_odds from the Kaggle "Ultimate UFC Dataset"
                      (ufc-master.csv; only the odds columns are taken -- its
                      stat columns leak, see research/model_rebuild_phase1.md)

`extract_*` functions build the committed data/model/odds_history.csv so the
pipeline never depends on a file in ~/Downloads again.
"""

from __future__ import annotations

import csv
import json
import math
import re
import subprocess
import unicodedata
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
ODDS_PATH = ROOT / "data" / "model" / "odds_history.csv"
COLUMNS = ["date", "fighter_1", "fighter_2", "odds_1", "odds_2", "source"]


def name_key(name, aliases=None):
    if not isinstance(name, str):
        return ""
    name = (aliases or {}).get(name.strip(), name.strip())
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z ]", "", s.lower().replace("-", " "))
    return re.sub(r"\s+", " ", s).strip()


def american_to_prob(odds):
    try:
        o = float(str(odds).replace("+", ""))
    except (TypeError, ValueError):
        return math.nan
    if not math.isfinite(o) or o == 0 or -100 < o < 100:
        return math.nan
    return 100 / (o + 100) if o > 0 else -o / (-o + 100)


def extract_ufc_master(path):
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            if r.get("R_odds") and r.get("B_odds"):
                rows.append([r["date"].strip(), r["R_fighter"].strip(), r["B_fighter"].strip(),
                             r["R_odds"].strip(), r["B_odds"].strip(), "ufc_master"])
    return rows


def extract_ledger(root=ROOT):
    """Read src/roiData.js through node (it is an ES module)."""
    script = (
        "import(process.argv[1]).then(({ROI_ENTRIES})=>{"
        "process.stdout.write(JSON.stringify(ROI_ENTRIES.map(e=>({d:e.eventDate,a:e.fighterA,b:e.fighterB,"
        "oa:e.oddsA,ob:e.oddsB,c:e.closing||null}))))})"
    )
    out = subprocess.run(["node", "-e", script, str(Path(root) / "src" / "roiData.js")],
                         capture_output=True, text=True, check=True).stdout
    rows = []
    for e in json.loads(out):
        if e["c"] and e["c"].get("oddsA") and e["c"].get("oddsB"):
            rows.append([e["d"], e["a"], e["b"], e["c"]["oddsA"], e["c"]["oddsB"], "ledger_close"])
        if e["oa"] and e["ob"]:
            rows.append([e["d"], e["a"], e["b"], e["oa"], e["ob"], "ledger_entry"])
    return rows


def write_odds_history(rows, path=ODDS_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows, columns=COLUMNS).drop_duplicates()
    df = df.sort_values(["date", "fighter_1", "fighter_2", "source"]).reset_index(drop=True)
    df.to_csv(path, index=False)
    return df


SOURCE_PRIORITY = {"ledger_close": 0, "ledger_entry": 1, "ufc_master": 2}


def attach_odds(dataset, odds, aliases=None):
    """Add a_odds, b_odds, market_p_a (no-vig), odds_source to `dataset`.

    Matched on the unordered normalized name pair within +/-1 day.
    """
    index = {}
    for r in odds.itertuples(index=False):
        k1, k2 = name_key(r.fighter_1, aliases), name_key(r.fighter_2, aliases)
        key = (r.date, frozenset((k1, k2)))
        prev = index.get(key)
        if prev is None or SOURCE_PRIORITY[r.source] < SOURCE_PRIORITY[prev[3]]:
            index[key] = (k1, r.odds_1, r.odds_2, r.source)
    a_odds, b_odds, mkt, src = [], [], [], []
    for r in dataset[["date", "a_name", "b_name"]].itertuples(index=False):
        ka, kb = name_key(r.a_name, aliases), name_key(r.b_name, aliases)
        hit = None
        d0 = date.fromisoformat(r.date)
        for delta in (0, -1, 1):
            hit = index.get(((d0 + timedelta(days=delta)).isoformat(), frozenset((ka, kb))))
            if hit:
                break
        if not hit:
            a_odds.append(None); b_odds.append(None); mkt.append(math.nan); src.append(None)
            continue
        k1, o1, o2, s = hit
        oa, ob = (o1, o2) if k1 == ka else (o2, o1)
        pa, pb = american_to_prob(oa), american_to_prob(ob)
        a_odds.append(oa); b_odds.append(ob); src.append(s)
        mkt.append(pa / (pa + pb) if math.isfinite(pa) and math.isfinite(pb) else math.nan)
    out = dataset.copy()
    out["a_odds"], out["b_odds"], out["market_p_a"], out["odds_source"] = a_odds, b_odds, mkt, src
    return out
