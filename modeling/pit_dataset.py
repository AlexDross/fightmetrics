"""Point-in-time (leak-free) UFC fight dataset.

Every feature on a bout row is computed ONLY from fights on strictly earlier
dates than the bout itself. This replaces ufc-master.csv as the training source:
that file's post-2019 striking/grappling averages include the fight being
predicted (see research/model_rebuild_phase1.md).

Pipeline:
    load_sources(dir)        -> bouts (one row per fight) + per-fight fighter stats
    build_dataset(...)       -> one row per bout with pre-fight a_*/b_* features

The leakage guarantee comes from build_dataset's structure: bouts are processed
in date batches; every row on date D is computed from fighter state BEFORE any
result or stat from date D is folded in. tests/test_pit_dataset.py proves it
with a perturbation test (rewrite a fight's outcome and stats; nothing on or
before that date may change).
"""

from __future__ import annotations

import hashlib
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fight_data_integrity import (  # noqa: E402
    bout_division,
    canonicalize_aggregate_inputs,
    load_required_csv,
)
from fight_event_dates import (  # noqa: E402
    apply_event_date_overrides,
    canonicalize_undated_events,
    normalize_date,
)
from fighter_profiles import read_tott_csv  # noqa: E402

BUILDER_VERSION = "pit_dataset_v2"

# Recency half-life for the *_rw features, in days.
RECENCY_HALF_LIFE_DAYS = 730.0
# Basic point-in-time ELO, kept only as a reference rating. Phase 3 replaces it.
ELO_BASE = 1500.0
ELO_K = 32.0

STAT_KEYS = (
    "kd", "sig_l", "sig_a", "tot_l", "tot_a", "td_l", "td_a", "sub", "rev",
    "ctrl", "head_l", "body_l", "leg_l", "dist_l", "clinch_l", "ground_l",
)


# ─── parsing ────────────────────────────────────────────────────────────────

def parse_event_date(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


def split_bout(bout):
    parts = re.split(r"\s+vs\.?\s+", str(bout).strip(), maxsplit=1)
    if len(parts) != 2:
        return None, None
    return parts[0].strip(), parts[1].strip()


def parse_of(value):
    """'7 of 13' -> (7, 13). Anything unparseable -> (0, 0)."""
    m = re.match(r"^\s*(\d+)\s+of\s+(\d+)\s*$", str(value))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def parse_clock(value):
    """'4:29' -> 269 seconds. '--' / blank -> 0."""
    m = re.match(r"^\s*(\d+):(\d{2})\s*$", str(value))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 0


def parse_int(value, default=0):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def round_lengths(time_format):
    """'3 Rnd (5-5-5)' -> [300, 300, 300]; 'No Time Limit' -> []."""
    m = re.search(r"\(([\d\-]+)\)", str(time_format))
    if not m:
        return []
    return [int(x) * 60 for x in m.group(1).split("-") if x.isdigit()]


def scheduled_rounds(time_format):
    m = re.match(r"^\s*(\d+)\s+Rnd", str(time_format))
    return int(m.group(1)) if m else None


def fight_duration_secs(time_format, finish_round, finish_time):
    lengths = round_lengths(time_format)
    rnd = max(1, finish_round)
    elapsed = parse_clock(finish_time)
    if not lengths:
        return elapsed or None
    prior = sum(lengths[: rnd - 1]) if rnd - 1 <= len(lengths) else sum(lengths)
    return prior + elapsed


def method_category(method):
    m = str(method).strip().lower()
    if m.startswith("decision"):
        return "DEC"
    if m.startswith("ko/tko") or m.startswith("tko"):
        return "KO"
    if m.startswith("submission"):
        return "SUB"
    if m.startswith("dq"):
        return "DQ"
    if m.startswith("overturned"):
        return "OVERTURNED"
    if m.startswith("could not continue"):
        return "CNC"
    return "OTHER"


def stable_flip(fight_id):
    """Deterministic ~50/50 corner assignment. UFCStats lists the WINNER first
    in ~64% of bouts, so source order must never become the A/B orientation."""
    return int(hashlib.sha1(fight_id.encode("utf-8")).hexdigest(), 16) % 2 == 1


# ─── loading ────────────────────────────────────────────────────────────────

def load_name_aliases(root=ROOT):
    import json
    path = Path(root) / "name_aliases.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def load_sources(source_dir, aliases=None):
    """Read the Greco/UFCStats CSVs and return (bouts_df, fight_stats, report).

    bouts_df: one row per bout with date, names, outcome, method, duration...
    fight_stats: {(fight_id, fighter_name): {stat: total}} summed over rounds.
    """
    source_dir = Path(source_dir)
    aliases = load_name_aliases() if aliases is None else aliases
    norm = lambda n: aliases.get(n.strip(), n.strip()) if isinstance(n, str) else n  # noqa: E731

    results = load_required_csv(source_dir / "ufc_fight_results.csv")
    events = load_required_csv(source_dir / "ufc_event_details.csv")
    details = load_required_csv(source_dir / "ufc_fight_details.csv")
    stats = load_required_csv(source_dir / "ufc_fight_stats.csv")
    for df in (results, details, stats):
        df["EVENT"] = df["EVENT"].str.strip()
        df["BOUT"] = df["BOUT"].str.strip()

    event_dates = dict(zip(events["EVENT"].str.strip(), events["DATE"].map(parse_event_date)))
    apply_event_date_overrides(event_dates)
    bouts_by_event = {
        ev: Counter(grp["BOUT"].dropna().astype(str)) for ev, grp in results.groupby("EVENT")
    }
    alias_map, unresolved = canonicalize_undated_events(bouts_by_event, event_dates)
    results, details, stats, _ = canonicalize_aggregate_inputs(results, details, stats, alias_map)

    # Per-fight stat totals (sum of round rows).
    stats["FIGHTER"] = stats["FIGHTER"].map(norm)
    fight_stats_by_bout = defaultdict(lambda: defaultdict(lambda: dict.fromkeys(STAT_KEYS, 0)))
    for row in stats.to_dict("records"):
        rec = fight_stats_by_bout[(row["EVENT"], row["BOUT"])][row["FIGHTER"]]
        rec["kd"] += parse_int(row.get("KD"))
        for key, col in (("sig", "SIG.STR."), ("tot", "TOTAL STR."), ("td", "TD")):
            landed, attempted = parse_of(row.get(col))
            rec[f"{key}_l"] += landed
            rec[f"{key}_a"] += attempted
        rec["sub"] += parse_int(row.get("SUB.ATT"))
        rec["rev"] += parse_int(row.get("REV."))
        rec["ctrl"] += parse_clock(row.get("CTRL"))
        for key, col in (("head_l", "HEAD"), ("body_l", "BODY"), ("leg_l", "LEG"),
                         ("dist_l", "DISTANCE"), ("clinch_l", "CLINCH"), ("ground_l", "GROUND")):
            rec[key] += parse_of(row.get(col))[0]

    rows = []
    skipped = Counter()
    for rd in results.to_dict("records"):
        ev = rd["EVENT"]
        d = normalize_date(event_dates.get(ev))
        if not d:
            skipped["undated"] += 1
            continue
        a_raw, b_raw = split_bout(rd["BOUT"])
        if not a_raw:
            skipped["unparseable_bout"] += 1
            continue
        a, b = norm(a_raw), norm(b_raw)
        outcome = str(rd.get("OUTCOME", "")).strip()
        if outcome == "W/L":
            winner = a
        elif outcome == "L/W":
            winner = b
        else:
            winner = None
        fid = str(rd.get("URL", "")).strip() or f"{ev}|{rd['BOUT']}"
        tf = str(rd.get("TIME FORMAT", "")).strip()
        fr = parse_int(rd.get("ROUND"), 1)
        wc = str(rd.get("WEIGHTCLASS", "")).strip()
        bout_stats = fight_stats_by_bout.get((ev, rd["BOUT"]), {})
        rows.append({
            "fight_id": fid,
            "date": d,
            "event": ev,
            "bout": rd["BOUT"],
            "name_1": a,
            "name_2": b,
            "outcome": outcome,
            "winner": winner,
            "method": method_category(rd.get("METHOD", "")),
            "finish_round": fr,
            "duration_secs": fight_duration_secs(tf, fr, rd.get("TIME", "")),
            "scheduled_rounds": scheduled_rounds(tf),
            "weightclass_raw": wc,
            "division": bout_division(wc),
            "is_title": int("title" in wc.lower()),
            "is_women": int(wc.lower().startswith("women") or "women's" in wc.lower()),
            "is_tournament_event": int(bool(re.search(r"Road to UFC|Ultimate Fighter", ev))),
            "stats_1": dict(bout_stats.get(a, {})) or None,
            "stats_2": dict(bout_stats.get(b, {})) or None,
        })
    bouts = pd.DataFrame(rows).sort_values(["date", "fight_id"]).reset_index(drop=True)
    dup = bouts["fight_id"].duplicated()
    if dup.any():
        skipped["duplicate_fight_id"] += int(dup.sum())
        bouts = bouts[~dup].reset_index(drop=True)
    report = {
        "results_rows": int(len(results)),
        "bouts": int(len(bouts)),
        "skipped": dict(skipped),
        "unresolved_undated_events": unresolved,
        "max_date": bouts["date"].max(),
        "min_date": bouts["date"].min(),
    }
    return bouts, report


def load_profiles(source_dir, aliases=None):
    aliases = load_name_aliases() if aliases is None else aliases
    path = Path(source_dir) / "ufc_fighter_tott.csv"
    if not path.is_file():
        return {}, []
    return read_tott_csv(path, aliases)


# ─── feature computation ────────────────────────────────────────────────────

def _days(d1, d2):
    return (date.fromisoformat(d2) - date.fromisoformat(d1)).days


def _rate(num, den, per=1.0):
    return num / den * per if den and den > 0 else math.nan


def fighter_features(history, bout_date, profile, elo):
    """Pre-fight features from `history` (fights strictly before bout_date).

    history: list of dicts appended in date order by build_dataset.
    """
    f = {}
    n = len(history)
    f["ufc_fights"] = n
    decisive = [h for h in history if h["result"] in ("W", "L")]
    f["wins"] = sum(h["result"] == "W" for h in history)
    f["losses"] = sum(h["result"] == "L" for h in history)
    f["draws"] = sum(h["result"] == "D" for h in history)
    f["no_contests"] = sum(h["result"] == "NC" for h in history)
    ws = ls = 0
    for h in reversed(history):
        if h["result"] == "NC":
            continue
        if h["result"] == "W" and ls == 0:
            ws += 1
        elif h["result"] == "L" and ws == 0:
            ls += 1
        else:
            break
    f["win_streak"], f["lose_streak"] = ws, ls
    for res, tag in (("W", "wins"), ("L", "losses")):
        for meth in ("KO", "SUB", "DEC"):
            f[f"{meth.lower()}_{tag}"] = sum(h["result"] == res and h["method"] == meth for h in history)
    f["title_fights"] = sum(h["is_title"] for h in history)
    f["five_round_fights"] = sum((h["scheduled_rounds"] or 0) >= 5 for h in history)
    f["rounds_fought"] = sum(h["finish_round"] for h in history)
    secs = sum(h["duration"] for h in history if h["stats"] is not None)
    f["minutes"] = secs / 60.0
    f["days_since_last"] = _days(history[-1]["date"], bout_date) if n else math.nan
    f["days_since_first"] = _days(history[0]["date"], bout_date) if n else math.nan

    # Date anchors: the runtime recomputes age / layoff at the event date from
    # these, so training rows and live predictions share one formula.
    dob = (profile or {}).get("dob")
    f["dob"] = dob
    f["last_fight_date"] = history[-1]["date"] if n else None
    f["first_fight_date"] = history[0]["date"] if n else None

    # Physical / age.
    f["age"] = _days(dob, bout_date) / 365.25 if dob else math.nan
    f["height_in"] = (profile or {}).get("ht") or math.nan
    f["reach_in"] = (profile or {}).get("rh") or math.nan
    stance = (profile or {}).get("st")
    f["southpaw"] = 1 if stance == "Southpaw" else 0 if stance else math.nan

    # Career totals (only fights with round stats count toward rates).
    tot = dict.fromkeys(STAT_KEYS, 0)
    opp = dict.fromkeys(STAT_KEYS, 0)
    for h in history:
        if h["stats"] is None or h["opp_stats"] is None:
            continue
        for k in STAT_KEYS:
            tot[k] += h["stats"][k]
            opp[k] += h["opp_stats"][k]
    for k in ("sig_l", "sig_a", "td_l", "td_a", "kd", "sub", "ctrl"):
        f[f"tot_{k}"] = tot[k]
        f[f"tot_opp_{k}"] = opp[k]
    f["slpm"] = _rate(tot["sig_l"], secs, 60)
    f["sapm"] = _rate(opp["sig_l"], secs, 60)
    f["str_diff_pm"] = f["slpm"] - f["sapm"] if secs else math.nan
    f["sig_acc"] = _rate(tot["sig_l"], tot["sig_a"])
    f["sig_def"] = 1 - _rate(opp["sig_l"], opp["sig_a"]) if opp["sig_a"] else math.nan
    f["td_per15"] = _rate(tot["td_l"], secs, 900)
    f["td_acc"] = _rate(tot["td_l"], tot["td_a"])
    f["td_def"] = 1 - _rate(opp["td_l"], opp["td_a"]) if opp["td_a"] else math.nan
    f["td_against_per15"] = _rate(opp["td_l"], secs, 900)
    f["sub_per15"] = _rate(tot["sub"], secs, 900)
    f["sub_against_per15"] = _rate(opp["sub"], secs, 900)
    f["kd_per15"] = _rate(tot["kd"], secs, 900)
    f["kd_against_per15"] = _rate(opp["kd"], secs, 900)
    f["ctrl_share"] = _rate(tot["ctrl"], secs)
    f["ctrl_against_share"] = _rate(opp["ctrl"], secs)
    f["head_share"] = _rate(tot["head_l"], tot["sig_l"])
    f["leg_share"] = _rate(tot["leg_l"], tot["sig_l"])
    f["distance_share"] = _rate(tot["dist_l"], tot["sig_l"])
    f["ground_share"] = _rate(tot["ground_l"], tot["sig_l"])

    # Recency-weighted rates: each fight weighted by 0.5 ** (age / half-life).
    rw = defaultdict(float)
    for h in history:
        w = 0.5 ** (_days(h["date"], bout_date) / RECENCY_HALF_LIFE_DAYS)
        if h["result"] in ("W", "L"):
            rw["wr_num"] += w * (h["result"] == "W")
            rw["wr_den"] += w
        if h["stats"] is None or h["opp_stats"] is None:
            continue
        rw["secs"] += w * h["duration"]
        for k in ("sig_l", "sig_a", "td_l", "td_a", "ctrl", "kd"):
            rw[k] += w * h["stats"][k]
            rw["o_" + k] += w * h["opp_stats"][k]
    f["win_rate_rw"] = _rate(rw["wr_num"], rw["wr_den"])
    f["slpm_rw"] = _rate(rw["sig_l"], rw["secs"], 60)
    f["sapm_rw"] = _rate(rw["o_sig_l"], rw["secs"], 60)
    f["sig_acc_rw"] = _rate(rw["sig_l"], rw["sig_a"])
    f["sig_def_rw"] = 1 - _rate(rw["o_sig_l"], rw["o_sig_a"]) if rw["o_sig_a"] else math.nan
    f["td_per15_rw"] = _rate(rw["td_l"], rw["secs"], 900)
    f["td_def_rw"] = 1 - _rate(rw["o_td_l"], rw["o_td_a"]) if rw["o_td_a"] else math.nan
    f["ctrl_share_rw"] = _rate(rw["ctrl"], rw["secs"])
    f["ctrl_against_share_rw"] = _rate(rw["o_ctrl"], rw["secs"])
    f["rw_minutes"] = rw["secs"] / 60.0

    # Recent form and durability.
    last3 = [h for h in decisive][-3:]
    f["last3_win_rate"] = sum(h["result"] == "W" for h in last3) / len(last3) if last3 else math.nan
    last = decisive[-1] if decisive else None
    f["last_fight_lost"] = (1 if last["result"] == "L" else 0) if last else math.nan
    f["last_loss_by_finish"] = (1 if last and last["result"] == "L" and last["method"] in ("KO", "SUB") else 0) if last else math.nan
    f["ko_losses_2y"] = sum(
        h["result"] == "L" and h["method"] == "KO" and _days(h["date"], bout_date) <= 730 for h in history
    )
    f["fights_2y"] = sum(_days(h["date"], bout_date) <= 730 for h in history)

    # Opponent quality: opponents' pre-fight UFC win% and ELO at the time.
    recent_opps = history[-5:]
    owp = [h["opp_pre_win_pct"] for h in recent_opps if not math.isnan(h["opp_pre_win_pct"])]
    f["opp_win_pct_last5"] = sum(owp) / len(owp) if owp else math.nan
    f["opp_elo_last5"] = sum(h["opp_pre_elo"] for h in recent_opps) / len(recent_opps) if recent_opps else math.nan
    f["elo_basic"] = elo
    return f


def _elo_update(ra, rb, score_a):
    ea = 1 / (1 + 10 ** ((rb - ra) / 400))
    return ra + ELO_K * (score_a - ea), rb + ELO_K * ((1 - score_a) - (1 - ea))


def _result_for(b, name, other):
    if b.winner == name:
        return "W"
    if b.winner == other:
        return "L"
    return "D" if b.outcome == "D/D" else "NC"


def _orient(b):
    flip = stable_flip(b.fight_id)
    if flip:
        return b.name_2, b.name_1, b.stats_2, b.stats_1
    return b.name_1, b.name_2, b.stats_1, b.stats_2


def _fold_day(bout_date, pending, histories, elos):
    """Fold one date's results into fighter state. Called only AFTER every
    feature for that date has been computed."""
    snapshot = {n: (len(histories[n]), elos[n]) for _, a, bb, _, _ in pending for n in (a, bb)}
    for b, a, bb, sa, sb in pending:
        res_a = _result_for(b, a, bb)
        res_b = {"W": "L", "L": "W"}.get(res_a, res_a)
        dur = b.duration_secs or 0
        both = sa is not None and sb is not None
        for name, opp_name, res, st, ost in ((a, bb, res_a, sa, sb), (bb, a, res_b, sb, sa)):
            oh = histories[opp_name][: snapshot[opp_name][0]]
            o_dec = [h for h in oh if h["result"] in ("W", "L")]
            histories[name].append({
                "date": bout_date, "result": res, "method": b.method,
                "finish_round": b.finish_round, "duration": dur,
                "scheduled_rounds": b.scheduled_rounds, "is_title": b.is_title,
                "stats": st if both else None,
                "opp_stats": ost if both else None,
                "opp_pre_win_pct": (sum(h["result"] == "W" for h in o_dec) / len(o_dec)) if o_dec else math.nan,
                "opp_pre_elo": snapshot[opp_name][1],
            })
        if res_a in ("W", "L", "D"):
            score = {"W": 1.0, "L": 0.0, "D": 0.5}[res_a]
            elos[a], elos[bb] = _elo_update(snapshot[a][1], snapshot[bb][1], score)


def replay(bouts, on_day=None, until=None):
    """Walk bouts in date order. `on_day(date, day_rows, histories, elos)` sees
    PRE-date state for each date; results are folded afterwards. Stops before
    any bout on or after `until` (YYYY-MM-DD). Returns (histories, elos)."""
    histories = defaultdict(list)
    elos = defaultdict(lambda: ELO_BASE)
    for bout_date, day in bouts.groupby("date", sort=True):
        if until is not None and bout_date >= until:
            break
        if on_day is not None:
            on_day(bout_date, day, histories, elos)
        pending = [(b, *_orient(b)) for b in day.itertuples(index=False)]
        _fold_day(bout_date, pending, histories, elos)
    return histories, elos


def snapshot_features(histories, elos, profiles, names, as_of):
    """Each fighter's pre-fight features for a hypothetical bout on `as_of`.
    Uses the SAME fighter_features as the training rows."""
    return {n: fighter_features(histories.get(n, []), as_of, profiles.get(n), elos.get(n, ELO_BASE))
            for n in names}


def build_dataset(bouts, profiles, ambiguous_names=()):
    """One row per bout; all a_*/b_* features from fights on earlier dates only."""
    ambiguous = set(ambiguous_names)
    out = []

    def on_day(bout_date, day, histories, elos):
        for b in day.itertuples(index=False):
            a, bb, sa, sb = _orient(b)
            res = _result_for(b, a, bb)
            row = {
                "fight_id": b.fight_id, "date": bout_date, "event": b.event,
                "division": b.division, "weightclass_raw": b.weightclass_raw,
                "is_title": b.is_title, "is_women": b.is_women,
                "is_tournament_event": b.is_tournament_event,
                "scheduled_rounds": b.scheduled_rounds,
                "a_name": a, "b_name": bb,
                "result": res,
                "a_win": 1 if res == "W" else 0 if res == "L" else math.nan,
                "method": b.method, "finish_round": b.finish_round,
                "duration_secs": b.duration_secs,
                "ambiguous_name": int(a in ambiguous or bb in ambiguous),
                "has_stats": int(sa is not None and sb is not None),
            }
            for side, name in (("a", a), ("b", bb)):
                feats = fighter_features(histories[name], bout_date, profiles.get(name), elos[name])
                for k, v in feats.items():
                    row[f"{side}_{k}"] = v
            out.append(row)

    replay(bouts, on_day)
    return pd.DataFrame(out)
