# Model rebuild, Phase 1: leak-free point-in-time dataset

**Date:** 2026-12-15 · **Branch:** `feat/pit-dataset` · **App behaviour changed:** none

## Why
v2 was trained by `explore_prediction_upgrade.py` on `ufc-master.csv` (Kaggle
"Ultimate UFC Dataset"). Its record columns (wins, losses, streaks) are
pre-fight, but its post-2019 performance averages (`avg_SIG_STR_*`,
`avg_TD_*`, `avg_SUB_ATT`) **include the fight being predicted**:

- 102 of 119 post-2019 debut rows carry nonzero "career" averages, e.g. Regina
  Tarin on 2026-02-28 shows 7.6 sig. strikes/min going into her UFC debut.
- The correlation between the sig-strike-accuracy difference and the winner jumps
  from 0.02 (2010–15) to 0.34 (2024+).

That is why the artifact reported 70.15% test accuracy while live v2 has run at
63.8% (188 live fights, Jul–Nov 2026) against the market's 69.7%.

## What was built
| File | Purpose |
|---|---|
| `modeling/pit_dataset.py` | Loads the Greco/UFCStats CSVs (same feed as `update-fighters.yml`, reusing its event-date and alias integrity helpers) and builds one row per bout with ~80 pre-fight features per corner |
| `modeling/odds_history.py` | Historical moneylines for evaluation: ledger closing → ledger entry → ufc-master odds columns only |
| `modeling/build_pit_dataset.py` | CLI; writes `data/model/pit_bouts.csv.gz` and `pit_manifest.json` (input SHA-256s, generator commit, coverage) |
| `data/model/odds_history.csv` | Committed odds extract (7,305 rows), so nothing depends on `~/Downloads` again |
| `modeling/tests/test_pit_dataset.py` | Leak and integrity tests, now run in CI |

**The leak-proof rule:** bouts are processed in date batches. Every row on date D
is computed from fighter state *before* any result or stat from D is folded in.
The perturbation test rewrites one fight's result and stats and asserts that
nothing on or before that date changes, and that the change does reach the
fighter's next bout.

**Corner orientation:** UFCStats lists the winner first in 64% of bouts, so
the A/B corners are assigned by a hash of the fight ID (A-win rate: 49.8%).

**Feature groups (per corner, all pre-fight):**
- **Record:** wins, losses, streaks, wins/losses by KO/SUB/DEC, title and five-round fights, rounds, minutes, layoff, career length.
- **Physical:** point-in-time age from DOB, height, reach, southpaw.
- **Career rates:** offense *and defense*: SLpM, SApM, striking differential, accuracy, striking defense, TD/15, TD accuracy, TD defense, TDs absorbed, sub attempts for and against, KD for and against, control share for and against, target and position shares.
- **Recency-weighted rates:** 2-year half-life.
- **Form and durability:** last-3 win rate, last loss by finish, KO losses in the last 2 years, fights in the last 2 years.
- **Opponent quality:** opponents' pre-fight win % and rating over the last 5.
- **Reference rating:** a basic point-in-time ELO (`elo_basic`).
- Raw totals are kept so Phase 3 can apply Bayesian shrinkage.

## Validation
- **Coverage:** 9,050 bouts (1993-11-12 → 2026-12-12), 8,892 decisive; 99.8% have round stats. 2,766 of 2,796 fighters matched a DOB/height/reach profile; 9 ambiguous shared names are flagged (`ambiguous_name`).
- **Debuts:** 0 of 2,849 debut corners carry any performance stat.
- **Record transitions:** 15,304 checked. All 51 mismatches are pre-2005 one-night tournaments (same fighter, same date); none after 2005.
- **Roster cross-check:** stats as of each fighter's latest fight match `src/fightersData.js` to rounding, e.g. Holloway SLpM 6.91 vs 6.92, SApM 4.61 vs 4.6, TD def 0.81 vs 0.81.
- **Signal is stable across eras:** the sig-accuracy difference correlates 0.04–0.13 with winning in every era, with no 0.34 spike.
- **Odds coverage since 2010:** 88.8%. Gaps are 2023–24 (74–80%) and Apr–Dec 2026 (ledger-only). These are missing in the source, not name mismatches.

## Honest baseline (sanity check, not the Phase 3 model)
A plain L2 logistic on ~20 clean differentials, with each year trained only on
earlier years:

| 2022–2026, fights with odds (n=2,191) | Accuracy | Log loss |
|---|---|---|
| Clean stats-only logistic | 61.7% | 0.648 |
| No-vig market | 69.1% | 0.595 |
| Market + clean stats blend | 68.9% | 0.594 |

- **The stats add essentially nothing beyond the market.** The blend weight on stats is −0.02, and the log-loss gain is within [−0.003, +0.000]. The old reports' "market + stats = 71%" was also a product of the leak.
- **The market weight in the blend is 1.12:** favourites win a little more often than the no-vig price implies (a known longshot bias).
- **The strongest clean signals are** age (by far), ratings, TD volume, striking defense, opponent quality and striking differential.

## What this means for Phase 3
The 70% figure was never real. The realistic target is a clean independent model
in the 63–66% range that is well calibrated. Beating the market requires signal
the market doesn't price, which a naive linear model on public stats does not
have. Phase 3 should try:
- shrinkage for low-minute fighters;
- a decaying, uncertainty-aware rating system (Glicko-style) and opponent-adjusted skill ratings;
- a non-linear age curve by division;
- gradient boosting.

All of it should be judged against market log loss on held-out years. A shipped
"accuracy" output should be market-anchored, including the favourite-longshot
correction.

## Reproduce
```bash
curl -sL -o main.zip https://github.com/Greco1899/scrape_ufc_stats/archive/refs/heads/main.zip && unzip -q main.zip
python3 modeling/build_pit_dataset.py --source-dir scrape_ufc_stats-main
python3 -m unittest discover -s modeling/tests -v
```
