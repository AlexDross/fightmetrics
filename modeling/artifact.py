"""Model artifact format (fm-model-artifact/1) and its Python runtime.

One JSON file fully describes a model: which per-fighter base values it reads,
how each feature is derived from them, and the fitted parameters. The app's JS
runtime (src/domain/modelV3/index.js) implements EXACTLY the same steps; the
parity fixture (modeling/tests/fixtures + src/domain/modelV3/__tests__) proves
they agree to 1e-12. No weight is ever hand-copied into JS again.

Pipeline for one matchup (A vs B on event_date):
  1. side value   v = base value from the fighter's feature-store record
                      (age / days_since_last / days_since_first are recomputed
                       from dates at event_date; everything else is as stored)
  2. shrink       v = (v*w + prior*k) / (w + k)   w = record[weight_base]
                      (NaN v with w = 0 becomes the prior)
  3. transform    'log1p' | null
  4. fill         NaN -> fill
  5. feature      x = vA - vB
  6. standardize  x = clip((x - center) / scale, -clip, +clip)
  7. margin       logistic: intercept + sum(coef * x)
                  gbdt:     base_margin + sum(tree leaves)
  8. symmetric    p = (sigmoid(m(A,B)) + 1 - sigmoid(m(B,A))) / 2
  9. calibration  p = sigmoid(a * logit(p))                (optional)
 10. market       pM = sigmoid(wm * logit(noVig) + ws * logit(p))   (optional,
                  only when a market price exists)
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import date

SCHEMA = "fm-model-artifact/1"
DATED_BASES = {"age": "dob", "days_since_last": "last_fight_date", "days_since_first": "first_fight_date"}


# ─── helpers shared with JS (keep operation order identical) ───────────────

def days_between(d1, d2):
    return (date.fromisoformat(d2) - date.fromisoformat(d1)).days


def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-z))


def logit(p):
    return math.log(p / (1.0 - p))


def _is_nan(v):
    return v is None or (isinstance(v, float) and math.isnan(v))


# ─── artifact I/O ───────────────────────────────────────────────────────────

def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def artifact_hash(artifact):
    body = {k: v for k, v in artifact.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


def finalize(artifact):
    a = copy.deepcopy(artifact)
    a["schema"] = SCHEMA
    a["hash"] = artifact_hash(a)
    return a


def validate(artifact):
    if artifact.get("schema") != SCHEMA:
        raise ValueError(f"unsupported artifact schema {artifact.get('schema')!r}")
    if artifact.get("hash") != artifact_hash(artifact):
        raise ValueError("artifact hash mismatch: file was edited by hand or corrupted")
    n = len(artifact["features"])
    if artifact["kind"] == "logistic" and len(artifact["logistic"]["coef"]) != n:
        raise ValueError("coef length does not match features")
    if artifact["kind"] not in ("logistic", "gbdt"):
        raise ValueError(f"unknown kind {artifact['kind']!r}")
    return artifact


def required_bases(artifact):
    out = set()
    for f in artifact["features"]:
        out.add(f["base"])
        if f.get("shrink"):
            out.add(f["shrink"]["weight_base"])
    return sorted(out)


# ─── runtime ────────────────────────────────────────────────────────────────

def side_value(record, feature, event_date):
    base = feature["base"]
    if base in DATED_BASES:
        anchor = record.get(DATED_BASES[base])
        v = days_between(anchor, event_date) if isinstance(anchor, str) and anchor else math.nan
        if base == "age" and not _is_nan(v):
            v = v / 365.25
    else:
        v = record.get(base)
        v = math.nan if _is_nan(v) else float(v)
    shrink = feature.get("shrink")
    if shrink:
        w = record.get(shrink["weight_base"])
        w = 0.0 if _is_nan(w) else float(w)
        k, prior = shrink["k"], shrink["prior"]
        v = prior if (_is_nan(v) or w <= 0) else (v * w + prior * k) / (w + k)
    t = feature.get("transform")
    if t == "log1p" and not _is_nan(v):
        v = math.log1p(v)
    elif t not in (None, "log1p"):
        raise ValueError(f"unknown transform {t!r}")
    if _is_nan(v):
        v = feature.get("fill", 0.0)
    return v


def vectorize(artifact, rec_a, rec_b, event_date):
    xs = []
    for f in artifact["features"]:
        x = side_value(rec_a, f, event_date) - side_value(rec_b, f, event_date)
        x = (x - f.get("center", 0.0)) / f.get("scale", 1.0)
        c = f.get("clip")
        if c is not None:
            x = max(-c, min(c, x))
        xs.append(x)
    return xs


def _tree_value(nodes, xs):
    i = 0
    while True:
        n = nodes[i]
        if "v" in n:
            return n["v"]
        i = n["l"] if xs[n["f"]] < n["t"] else n["r"]


def margin(artifact, xs):
    if artifact["kind"] == "logistic":
        m = artifact["logistic"].get("intercept", 0.0)
        for c, x in zip(artifact["logistic"]["coef"], xs):
            m += c * x
        return m
    g = artifact["gbdt"]
    m = g.get("base_margin", 0.0)
    for tree in g["trees"]:
        m += _tree_value(tree, xs)
    return m


def predict(artifact, rec_a, rec_b, event_date, market_p_a=None):
    xa = vectorize(artifact, rec_a, rec_b, event_date)
    xb = vectorize(artifact, rec_b, rec_a, event_date)
    p = (sigmoid(margin(artifact, xa)) + (1.0 - sigmoid(margin(artifact, xb)))) / 2.0
    cal = artifact.get("calibration")
    if cal and cal.get("type") == "logit_scale":
        p = sigmoid(cal["a"] * logit(p))
    out = {"p_a": p, "features": xa}
    if artifact["kind"] == "logistic":
        out["contributions"] = [c * x for c, x in zip(artifact["logistic"]["coef"], xa)]
    mk = artifact.get("market")
    if mk and market_p_a is not None and 0.0 < market_p_a < 1.0:
        out["p_a_market"] = sigmoid(mk["w_market"] * logit(market_p_a) + mk["w_model"] * logit(p))
    return out


def record_from_row(row, side):
    """A feature-store-shaped record from a pit_bouts row (side 'a' or 'b'),
    so training and live prediction share side_value()/vectorize()."""
    prefix = side + "_"
    return {k[len(prefix):]: v for k, v in row.items() if k.startswith(prefix)}


PROFILE_KEYS = ("dob", "height_in", "reach_in", "southpaw")


def profile_record(profile):
    """Map a tale-of-the-tape profile (fighter_profiles.load_tott_profiles
    shape) onto store keys."""
    if not profile:
        return {}
    st = profile.get("st")
    return {"dob": profile.get("dob"), "height_in": profile.get("ht"), "reach_in": profile.get("rh"),
            "southpaw": (1 if st == "Southpaw" else 0) if st else None}


def record_for(store, name, profile=None, known_ufc_fights=0):
    """Store record for `name`; a fighter with no UFC history gets the debut
    template plus whatever profile values (dob/height/reach/stance) the caller
    knows -- exactly what a training row for a debut contains.
    Mirrors recordFor in src/domain/modelV3/index.js."""
    hit = store["fighters"].get(name)
    if hit is not None:
        return hit, "store"
    if known_ufc_fights and known_ufc_fights > 0:
        # A veteran the store cannot find (name mismatch): never score them as
        # a debutant. Callers must treat this as "no prediction".
        return None, "missing"
    rec = dict(store["debut"])
    for k, v in (profile or {}).items():
        if k in PROFILE_KEYS and v is not None and k in rec:
            rec[k] = v
    return rec, "debut"
