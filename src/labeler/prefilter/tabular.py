from __future__ import annotations

import json
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from labeler import ARTIFACTS_DIR, REPO_ROOT
from labeler.policy import Policy
from labeler.prefilter import features as F
from labeler.prefilter.rules import CompiledPack
from labeler.schemas import Posting
from labeler.sources import not_provided

WORK_DIR = ARTIFACTS_DIR / "models" / "prefilter"
MODELS_DIR = REPO_ROOT / "models"
TEXT_FEATURE = "tfidf_logit"
ITER_GRID = (150, 300, 600, 1000, 2000)
PARAMS: dict[str, Any] = {
    "objective": "binary", "learning_rate": 0.03, "num_leaves": 15, "min_child_samples": 20,
    "subsample": 0.8, "subsample_freq": 1, "colsample_bytree": 0.7, "reg_lambda": 1.0,
    "min_data_per_group": 20, "cat_smooth": 10.0, "verbose": -1, "n_jobs": 4, "random_state": F.SEED,
}
MIN_CATEGORY_COUNT = 10
BACKGROUND_SIZE = 512
BACKGROUND_SEED = F.SEED


@lru_cache(maxsize=4)
def background_postings(n: int, seed: int = BACKGROUND_SEED) -> tuple[Posting, ...]:
    from labeler.data import load_split, to_postings

    df = load_split("dev_train")
    order = np.random.default_rng(seed).permutation(len(df))[:n]
    return tuple(to_postings(df.iloc[order]))


class TabularFeaturizer:
    def __init__(self, pack_policy: Policy, categories: dict[str, list[str]] | None = None) -> None:
        self.pack_policy = pack_policy
        self.pack = CompiledPack(pack_policy)
        self.categories = categories or {}

    def row(self, p: Posting, signals: list | None = None, parts: dict[str, tuple[int, ...]] | None = None) -> dict[str, Any]:
        signals = self.pack.scan(p) if signals is None else signals
        out: dict[str, Any] = F.engineered(p, parts)
        out.update(F.rule_features(signals, self.pack.section_ids))
        out.update(F.categoricals(p))
        return out

    def frame(self, rows: list[dict[str, Any]]) -> pd.DataFrame:
        df = pd.DataFrame(rows)
        for c in F.CATEGORICALS:
            df[c] = pd.Categorical(df[c].where(df[c].isin(self.categories[c])), categories=self.categories[c])
        return df

    def fit_categories(self, rows: list[dict[str, Any]]) -> None:
        df = pd.DataFrame(rows)
        self.categories = {}
        for c in F.CATEGORICALS:
            counts = df[c].value_counts()
            self.categories[c] = sorted(counts[counts >= MIN_CATEGORY_COUNT].index.tolist())


def _fit(x: pd.DataFrame, y: np.ndarray, n_iter: int):
    import lightgbm as lgb

    params = PARAMS | {"n_estimators": n_iter, "scale_pos_weight": float((y == 0).sum() / max(1, y.sum()))}
    return lgb.LGBMClassifier(**params).fit(x, y, categorical_feature=list(F.CATEGORICALS))


def _oof(x: pd.DataFrame, y: np.ndarray, folds: np.ndarray) -> dict[int, np.ndarray]:
    out = {n: np.zeros(len(y)) for n in ITER_GRID}
    for k in range(F.N_FOLDS):
        tr, va = folds != k, folds == k
        m = _fit(x[tr], y[tr], max(ITER_GRID))
        for n in ITER_GRID:
            out[n][va] = m.predict(x[va], raw_score=True, num_iteration=n)
    return out


def train_tabular(out: Path | None) -> dict[str, Any]:
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

    from labeler.data import load_split
    from labeler.policy import load_policy
    from labeler.prefilter.text_models import OOF_PATH, fit_platt

    t0 = time.perf_counter()
    df = load_split("dev_train")
    y = F.labels_of(df)
    folds = F.cv_folds(y)
    policy = load_policy("v1")
    fz = TabularFeaturizer(policy)
    rows = [fz.row(p) for p in F.postings_of(df)]
    fz.fit_categories(rows)
    x = fz.frame(rows)
    tf = pd.read_parquet(OOF_PATH)
    if not (tf.job_id.to_numpy() == df.job_id.to_numpy()).all():
        raise RuntimeError("TF-IDF OOF rows do not line up with dev_train; re-run `labeler prefilter tfidf train`")
    x_text = x.assign(**{TEXT_FEATURE: F.logit(tf.prob.to_numpy())})

    summary: dict[str, Any] = {"feature_pack": {"version": policy.version, "content_hash": policy.content_hash()}}
    for name, frame in (("tabular_notext", x), ("tabular", x_text)):
        oof = _oof(frame, y, folds)
        grid = {n: float(average_precision_score(y, oof[n])) for n in ITER_GRID}
        best_n = max(ITER_GRID, key=lambda n: grid[n])
        a, b = fit_platt(oof[best_n], y)
        oof_p = F.sigmoid(a * oof[best_n] + b)
        model = _fit(frame, y, best_n)
        gain = model.booster_.feature_importance("gain")
        imp = sorted(zip(frame.columns, gain / gain.sum(), strict=True), key=lambda t: -t[1])
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"job_id": df.job_id, "fold": folds, "fraudulent": y, "score": oof[best_n], "prob": oof_p}).to_parquet(
            WORK_DIR / f"oof_{name}.parquet", index=False)
        target_dir = MODELS_DIR if name == "tabular" else WORK_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        model.booster_.save_model(str(target_dir / f"{name}.txt"))
        meta = {
            "name": name, "features": list(frame.columns), "categoricals": list(F.CATEGORICALS),
            "categories": fz.categories, "n_iter": best_n, "platt": [a, b], "train_prior": float(y.mean()),
            "text_feature": TEXT_FEATURE if name == "tabular" else None,
            "feature_pack": policy.model_dump(mode="json"), "params": PARAMS,
        }
        (target_dir / f"{name}_meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
        summary[name] = {
            "iter_grid_oof_pr_auc": {str(k): v for k, v in grid.items()}, "chosen_n_iter": best_n, "platt": [a, b],
            "oof": {"roc_auc": float(roc_auc_score(y, oof_p)), "pr_auc": float(average_precision_score(y, oof_p)),
                    "brier": float(brier_score_loss(y, oof_p))},
            "n_features": frame.shape[1],
            "importance_gain_share_top25": [(f, round(float(v), 4)) for f, v in imp[:25]],
        }
    summary["seconds"] = round(time.perf_counter() - t0, 1)
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    print(text)
    if out:
        out.write_text(text + "\n")
    return summary


class TabularModel:
    def __init__(self, directory: Path = MODELS_DIR, name: str = "tabular", background_size: int = BACKGROUND_SIZE) -> None:
        import lightgbm as lgb

        self.meta = json.loads((Path(directory) / f"{name}_meta.json").read_text())
        self.booster = lgb.Booster(model_file=str(Path(directory) / f"{name}.txt"))
        self.featurizer = TabularFeaturizer(Policy.model_validate(self.meta["feature_pack"]), self.meta["categories"])
        self.pack_hash = self.featurizer.pack_policy.content_hash()
        self.cat_codes = {c: {v: float(i) for i, v in enumerate(self.meta["categories"][c])} for c in self.meta["categoricals"]}
        self.background_size = background_size
        self._background: tuple[tuple[Posting, ...], list[list], list[dict[str, tuple[int, ...]]]] | None = None
        self._arrays: dict[str, Any] | None = None
        self._plan = self._column_plan()

    def _column_plan(self) -> dict[str, Any] | None:
        sids = list(self.featurizer.pack.section_ids)
        rule = {f"rule_{sid.replace('§', 's')}_{kind}": (kind, k) for k, sid in enumerate(sids) for kind in ("hits", "distinct")}
        rule["rule_sections_hit"] = ("sections", -1)
        deps, rules, whole = {}, {}, {}
        for j, f in enumerate(self.meta["features"]):
            if f == self.meta["text_feature"]:
                continue
            if f in rule:
                rules[j] = rule[f]
            elif f in F.WHOLE_TEXT_KEYS:
                whole[j] = f
            elif f in F.FEATURE_FIELDS:
                deps[j] = frozenset(F.FEATURE_FIELDS[f])
            else:
                return None
        if any(len(s.patterns) > 64 for s in self.featurizer.pack.sections):
            return None
        return {"deps": deps, "rules": rules, "whole": whole, "sections": {sid: k for k, sid in enumerate(sids)},
                "cpid": self.meta["features"].index("company_profile_in_description")
                if "company_profile_in_description" in self.meta["features"] else None}

    def frame(self, postings: list[Posting], tfidf_probs: np.ndarray | None, signals: list[list] | None = None) -> pd.DataFrame:
        rows = [self.featurizer.row(p, None if signals is None else signals[i]) for i, p in enumerate(postings)]
        x = self.featurizer.frame(rows)
        if self.meta["text_feature"]:
            x[self.meta["text_feature"]] = F.logit(np.asarray(tfidf_probs))
        return x[self.meta["features"]]

    def _matrix(self, rows: list[dict[str, Any]], tf_logit: np.ndarray | None) -> np.ndarray:
        feats = self.meta["features"]
        text_feature = self.meta["text_feature"]
        x = np.full((len(rows), len(feats)), np.nan)
        for r, row in enumerate(rows):
            for j, f in enumerate(feats):
                if f in self.cat_codes:
                    x[r, j] = self.cat_codes[f].get(row[f], np.nan)
                elif f == text_feature:
                    x[r, j] = tf_logit[r]
                else:
                    x[r, j] = row[f]
        return x

    def matrix(self, postings: list[Posting], tfidf_probs: np.ndarray | None, signals: list[list] | None = None) -> np.ndarray:
        tf_logit = F.logit(np.asarray(tfidf_probs)) if self.meta["text_feature"] else None
        rows = [self.featurizer.row(p, None if signals is None else signals[r]) for r, p in enumerate(postings)]
        return self._matrix(rows, tf_logit)

    def raw(self, postings: list[Posting], tfidf_probs: np.ndarray | None = None, signals: list[list] | None = None,
            use_pandas: bool = False) -> np.ndarray:
        x = self.frame(postings, tfidf_probs, signals) if use_pandas else self.matrix(postings, tfidf_probs, signals)
        return self.booster.predict(x, raw_score=True, num_iteration=self.meta["n_iter"], num_threads=1)

    def background(self) -> tuple[tuple[Posting, ...], list[list], list[dict[str, tuple[int, ...]]]]:
        if self._background is None or len(self._background[0]) != self.background_size:
            posts = background_postings(self.background_size)
            self._background = (posts, [self.featurizer.pack.scan(p) for p in posts], [F.text_parts(p) for p in posts])
        return self._background

    def hybrid_rows(self, posting: Posting, signals: list | None = None) -> list[dict[str, Any]]:
        missing = set(not_provided(posting))
        signals = self.featurizer.pack.scan(posting) if signals is None else signals
        own = [s for s in signals if s.field not in missing]
        own_parts = {f: F.field_parts(posting.text_of(f)) for f in F.TEXT_FIELDS if f not in missing}
        rows = []
        for bp, bs, bparts in zip(*self.background(), strict=True):
            h = posting.model_copy(update={f: getattr(bp, f) for f in missing})
            parts = {f: bparts[f] if f in missing else own_parts[f] for f in F.TEXT_FIELDS}
            rows.append(self.featurizer.row(h, own + [s for s in bs if s.field in missing], parts))
        return rows

    def _rule_arrays(self, signals_of: list[list], fields: tuple[str, ...]) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
        secs = self._plan["sections"]
        counts = {f: np.zeros((len(signals_of), len(secs)), dtype=np.int64) for f in fields}
        masks = {f: np.zeros((len(signals_of), len(secs)), dtype=np.uint64) for f in fields}
        for i, sigs in enumerate(signals_of):
            for s in sigs:
                if s.kind == "pattern" and s.section in secs and s.field in counts:
                    counts[s.field][i, secs[s.section]] += 1
                    masks[s.field][i, secs[s.section]] |= np.uint64(1 << s.hint_index)
        return counts, masks

    def background_arrays(self) -> dict[str, Any]:
        if self._arrays is None or len(self._arrays["profiles"]) != self.background_size:
            posts, sigs, parts = self.background()
            rows = [self.featurizer.row(bp, bs, bparts) for bp, bs, bparts in zip(posts, sigs, parts, strict=True)]
            x = self._matrix(rows, np.full(len(rows), np.nan) if self.meta["text_feature"] else None)
            counts, masks = self._rule_arrays(sigs, self.featurizer.pack.fields)
            self._arrays = {"x": x, "parts": {f: np.array([p[f] for p in parts], dtype=np.int64) for f in F.TEXT_FIELDS},
                            "counts": counts, "masks": masks, "profiles": [p.text_of("company_profile") for p in posts],
                            "descriptions": [p.text_of("description") for p in posts]}
        return self._arrays

    def hybrid_matrix(self, posting: Posting, signals: list | None = None, tf_logit: float | None = None) -> np.ndarray:
        plan = self._plan
        if plan is None:
            rows = self.hybrid_rows(posting, signals)
            return self._matrix(rows, None if tf_logit is None else np.full(len(rows), tf_logit))
        missing = frozenset(not_provided(posting))
        signals = self.featurizer.pack.scan(posting) if signals is None else signals
        own = [s for s in signals if s.field not in missing]
        bg = self.background_arrays()
        n = len(bg["profiles"])
        x = np.repeat(self._matrix([self.featurizer.row(posting, own)], None if tf_logit is None else np.array([tf_logit])), n, axis=0)
        cols = [j for j, d in plan["deps"].items() if d <= missing]
        x[:, cols] = bg["x"][:, cols]
        if missing & set(F.TEXT_FIELDS):
            tot = np.zeros((n, len(F.field_parts(""))), dtype=np.int64)
            for f in F.TEXT_FIELDS:
                tot += bg["parts"][f] if f in missing else np.asarray(F.field_parts(posting.text_of(f)), dtype=np.int64)
            whole = F.whole_text_columns(tot)
            for j, name in plan["whole"].items():
                x[:, j] = whole[name]
        j = plan["cpid"]
        if j is not None and len(missing & {"company_profile", "description"}) == 1:
            profiles = bg["profiles"] if "company_profile" in missing else [posting.text_of("company_profile")] * n
            descriptions = bg["descriptions"] if "description" in missing else [posting.text_of("description")] * n
            x[:, j] = [float(bool(p.strip()) and p.strip()[:60] in d) for p, d in zip(profiles, descriptions, strict=True)]
        scanned = [f for f in self.featurizer.pack.fields if f in missing]
        if scanned:
            oc, om = self._rule_arrays([own], self.featurizer.pack.fields)
            counts = np.zeros((n, len(plan["sections"])), dtype=np.int64)
            masks = np.zeros((n, len(plan["sections"])), dtype=np.uint64)
            for f in self.featurizer.pack.fields:
                counts += oc[f] + (bg["counts"][f] if f in missing else 0)
                masks |= om[f] | (bg["masks"][f] if f in missing else np.uint64(0))
            for j, (kind, k) in plan["rules"].items():
                if kind == "hits":
                    x[:, j] = counts[:, k]
                elif kind == "distinct":
                    x[:, j] = np.bitwise_count(masks[:, k])
                else:
                    x[:, j] = (counts > 0).sum(axis=1)
        return x

    def proba(self, postings: list[Posting], tfidf_probs: np.ndarray | None = None, signals: list[list] | None = None) -> np.ndarray:
        a, b = self.meta["platt"]
        partial = [i for i, p in enumerate(postings) if not_provided(p)]
        if not partial:
            return F.sigmoid(a * self.raw(postings, tfidf_probs, signals) + b)
        out = np.zeros(len(postings))
        skip = set(partial)
        full = [i for i in range(len(postings)) if i not in skip]
        if full:
            sub = None if tfidf_probs is None else np.asarray(tfidf_probs)[full]
            out[full] = F.sigmoid(a * self.raw([postings[i] for i in full], sub, None if signals is None else [signals[i] for i in full]) + b)
        tf_logit = F.logit(np.asarray(tfidf_probs)) if self.meta["text_feature"] else None
        for i in partial:
            x = self.hybrid_matrix(postings[i], None if signals is None else signals[i], None if tf_logit is None else float(tf_logit[i]))
            raw = self.booster.predict(x, raw_score=True, num_iteration=self.meta["n_iter"], num_threads=1)
            out[i] = float(np.mean(F.sigmoid(a * raw + b)))
        return out
