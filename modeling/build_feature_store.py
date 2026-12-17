"""Build the app's fighter feature store for a model artifact.

    python3 modeling/build_feature_store.py --source-dir <Greco CSVs> \
        --artifact src/model/artifact.json --out src/model/featureStore.json

For every fighter with UFC history, the store holds the base values the artifact reads, computed
by the SAME pit_dataset.fighter_features used for training rows, as of --as-of
(default: the day after the latest bout in the feed). The runtime recomputes the
date-dependent bases (age, days_since_last, days_since_first) at the event date.

A `__debut__` record holds the features of a fighter with no UFC history, so a
debutant missing from the feed is scored exactly as training scored debuts.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from modeling.artifact import DATED_BASES, PROFILE_KEYS, artifact_hash, required_bases, validate  # noqa: E402
from modeling.pit_dataset import (  # noqa: E402
    BUILDER_VERSION, ELO_BASE, fighter_features, load_name_aliases, load_profiles,
    load_sources, replay,
)

STORE_SCHEMA = "fm-feature-store/1"
ANCHORS = ("dob", "last_fight_date", "first_fight_date")


def roster_names(root=ROOT):
    text = (Path(root) / "src" / "fightersData.js").read_text()
    names = []
    for m in re.finditer(r"\{n:'((?:\\.|[^'\\])*)'", text):
        names.append(m.group(1).replace("\\'", "'").replace("\\\\", "\\"))
    return names


def _clean(v):
    if isinstance(v, float):
        return None if math.isnan(v) else v
    return v


def build_store(bouts, profiles, artifact, as_of):
    bases = required_bases(artifact)
    # Dated bases are recomputed from their anchor dates at the event date,
    # so storing an as-of value would only invite someone to read it.
    keep = sorted((set(bases) - set(DATED_BASES)) | set(ANCHORS) | set(PROFILE_KEYS) | {"ufc_fights"})
    histories, elos = replay(bouts, until=as_of)
    # Every fighter with UFC history: a returning veteran must never be scored
    # as a debutant because they were filtered out.
    names = {n for n, h in histories.items() if h}
    fighters = {}
    for n in sorted(names):
        f = fighter_features(histories[n], as_of, profiles.get(n), elos.get(n, ELO_BASE))
        fighters[n] = {k: _clean(f.get(k)) for k in keep}
    debut = fighter_features([], as_of, None, ELO_BASE)
    return {
        "schema": STORE_SCHEMA,
        "asOf": as_of,
        "artifactVersion": artifact["version"],
        "artifactHash": artifact["hash"],
        "builderVersion": BUILDER_VERSION,
        "bases": keep,
        "debut": {k: _clean(debut.get(k)) for k in keep},
        "fighters": fighters,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source-dir", default=str(ROOT))
    ap.add_argument("--artifact", default=str(ROOT / "src" / "model" / "artifact.json"))
    ap.add_argument("--out", default=str(ROOT / "src" / "model" / "featureStore.json"))
    ap.add_argument("--as-of", default=None)
    args = ap.parse_args(argv)

    artifact_path = Path(args.artifact)
    if not artifact_path.is_file():
        print(f"no artifact at {artifact_path}; nothing to build")
        return 0
    artifact = validate(json.loads(artifact_path.read_text()))
    aliases = load_name_aliases()
    bouts, report = load_sources(args.source_dir, aliases)
    profiles, _ = load_profiles(args.source_dir, aliases)
    if not profiles:
        raise SystemExit("ufc_fighter_tott.csv missing: ages/heights/reach would be blank")
    as_of = args.as_of or (date.fromisoformat(report["max_date"]) + timedelta(days=1)).isoformat()
    roster = roster_names()
    store = build_store(bouts, profiles, artifact, as_of)
    missing = [n for n in roster if n not in store["fighters"]]
    store["rosterCoverage"] = {"roster": len(roster), "missing": len(missing)}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(store, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")
    assert store["artifactHash"] == artifact_hash(artifact)
    print(json.dumps({"asOf": as_of, "fighters": len(store["fighters"]),
                      "rosterMissing": len(missing), "bytes": out.stat().st_size}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
