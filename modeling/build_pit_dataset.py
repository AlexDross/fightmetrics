"""Build the committed point-in-time training dataset.

    python3 modeling/build_pit_dataset.py --source-dir <dir with Greco CSVs>

Writes:
    data/model/pit_bouts.csv.gz     one row per UFC bout, pre-fight a_*/b_* features,
                                    outcome, and (where known) moneyline odds
    data/model/pit_manifest.json    input hashes, row counts, coverage, versions

The Greco CSVs come from github.com/Greco1899/scrape_ufc_stats (the same feed
update-fighters.yml downloads). ufc_fighter_tott.csv supplies DOB/height/reach.

Odds come from the committed data/model/odds_history.csv. Refresh it with
--refresh-odds (needs ufc-master.csv for the pre-April-2026 history; the app
ledger supplies everything since).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modeling.odds_history import (  # noqa: E402
    ODDS_PATH, attach_odds, extract_ledger, extract_ufc_master, write_odds_history,
)
from modeling.pit_dataset import (  # noqa: E402
    BUILDER_VERSION, build_dataset, load_name_aliases, load_profiles, load_sources,
)

OUT_DIR = ROOT / "data" / "model"
SOURCE_FILES = (
    "ufc_fight_results.csv", "ufc_event_details.csv", "ufc_fight_details.csv",
    "ufc_fight_stats.csv", "ufc_fighter_tott.csv",
)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git_sha():
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-dir", default=str(ROOT))
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--refresh-odds", action="store_true")
    ap.add_argument("--ufc-master", default=str(Path.home() / "Downloads/UltimateUFCDatabase/ufc-master.csv"))
    args = ap.parse_args(argv)

    src = Path(args.source_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    aliases = load_name_aliases()

    if args.refresh_odds:
        rows = extract_ledger()
        if Path(args.ufc_master).is_file():
            rows += extract_ufc_master(args.ufc_master)
        else:
            # Keep the historical rows already committed rather than dropping them.
            old = pd.read_csv(ODDS_PATH)
            rows += old[old.source == "ufc_master"].values.tolist()
        write_odds_history(rows)
    odds = pd.read_csv(ODDS_PATH, dtype=str)

    bouts, report = load_sources(src, aliases)
    profiles, ambiguous = load_profiles(src, aliases)
    if not profiles:
        raise SystemExit(f"ufc_fighter_tott.csv missing in {src}: ages/heights/reach would be blank")
    df = build_dataset(bouts, profiles, ambiguous)
    df = attach_odds(df, odds, aliases)

    out_csv = out_dir / "pit_bouts.csv.gz"
    # mtime=0 keeps the gzip byte-stable for identical content.
    df.to_csv(out_csv, index=False, float_format="%.6g",
              compression={"method": "gzip", "mtime": 0})

    decisive = df[df.a_win.notna()]
    manifest = {
        "builderVersion": BUILDER_VERSION,
        "generatorCommit": git_sha(),
        "builtAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": {f: sha256(src / f) for f in SOURCE_FILES if (src / f).is_file()},
        "oddsHistorySha256": sha256(ODDS_PATH),
        "outputSha256": sha256(out_csv),
        "rows": int(len(df)),
        "decisiveRows": int(len(decisive)),
        "columns": len(df.columns),
        "dateRange": [df.date.min(), df.date.max()],
        "load": report,
        "profilesMatched": int(sum(n in profiles for n in pd.concat([df.a_name, df.b_name]).unique())),
        "fightersTotal": int(pd.concat([df.a_name, df.b_name]).nunique()),
        "ambiguousNames": ambiguous,
        "oddsCoverageSince2010": round(float(df[df.date >= "2010-01-01"].market_p_a.notna().mean()), 4),
        "oddsSources": df.odds_source.value_counts().to_dict(),
        "aWinRate": round(float(decisive.a_win.mean()), 4),
    }
    (out_dir / "pit_manifest.json").write_text(json.dumps(manifest, indent=2, default=str) + "\n")
    print(json.dumps({k: manifest[k] for k in ("rows", "dateRange", "oddsCoverageSince2010", "aWinRate")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
