# modeling/: the prediction pipeline

Python owns every number the model uses. The app only executes a generated
model file; it never holds a hand-copied weight.

```
Greco/UFCStats CSVs ──► pit_dataset.py ──► data/model/pit_bouts.csv.gz   (training rows)
                              │
                              └─► build_feature_store.py ──► src/model/featureStore.json
                                                                  (live rows, same code)
training (Phase 3) ──► artifact.finalize() ──► src/model/artifact.json
                                                       │
src/domain/modelV3/index.js  ◄── executes artifact + store in the app
```

| File | Role |
|---|---|
| `pit_dataset.py` | Point-in-time features. A bout on date D only sees fights before D. `fighter_features` is the single feature function for training AND live. |
| `odds_history.py` | Evaluation odds (ledger closing/entry, ufc-master odds columns). |
| `build_pit_dataset.py` | Writes the training dataset and its manifest. |
| `artifact.py` | Model file format `fm-model-artifact/1` plus the Python reference runtime (`predict`). A hash in the file rejects hand edits. |
| `build_feature_store.py` | Each fighter's current features for the active artifact; refreshed by `update-fighters.yml`. |
| `tests/` | Leak (perturbation), train/serve skew, and Python→JS parity tests. All run in CI. |

## Guarantees (each enforced by a test)
- **No leakage:** rewriting a fight's result and stats changes nothing on or before its date (`test_pit_dataset.py`).
- **No train/serve skew:** for every bout, the live store gives the same feature vector as the training row (`test_artifact.py::SkewTests`; also checked on 294 real bouts).
- **No Python/JS drift:** `src/domain/modelV3/__tests__/parity.test.js` replays Python's outputs to 1e-12. Regenerate the fixture with `python3 modeling/tests/parity_fixture.py --write` after changing the runtime, in BOTH languages.
- **No silent debut:** a roster fighter with UFC fights who is missing from the store comes back as `missing`, never as a debutant.

## Known data gaps
- 93 roster rows (`src/fightersData.js`) don't match any ufcstats name. Most are retired legacy duplicates or misspellings (e.g. `Youssef Zalel` vs `Youssef Zalal`, `Bobby Green` vs `King Green`, `Weili Zhang` vs `Zhang Weili`). These need `name_aliases.json` entries before v3 can score them.
- Odds are missing for parts of 2023–24 and Apr–Dec 2026, outside the app ledger.
