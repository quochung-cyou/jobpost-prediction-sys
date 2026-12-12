from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd

from labeler import ARTIFACTS_DIR, REPO_ROOT
from labeler.prefilter import features as F

WORK_DIR = ARTIFACTS_DIR / "models" / "prefilter"
OOF_PATH = WORK_DIR / "oof_tfidf.parquet"
SERVE_PATH = REPO_ROOT / "models" / "tfidf.joblib"
C_GRID = (1.0, 4.0, 16.0, 64.0)

WORD = {"analyzer": "word", "ngram_range": (1, 2), "min_df": 2, "max_df": 0.95, "max_features": 100_000,
        "sublinear_tf": True, "strip_accents": "unicode", "dtype": np.float32}
CHAR = {"analyzer": "char_wb", "ngram_range": (3, 5), "min_df": 3, "max_features": 150_000,
        "sublinear_tf": True, "dtype": np.float32}


class TfidfModel:
    def __init__(self, C: float = 1.0) -> None:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import LogisticRegression

        self.word = TfidfVectorizer(**WORD)
        self.char = TfidfVectorizer(**CHAR)
        self.lr = LogisticRegression(C=C, class_weight="balanced", solver="liblinear", max_iter=2000)
        self.platt: tuple[float, float] | None = None
        self.train_prior: float | None = None

    def _x(self, texts: list[str], fit: bool = False):
        from scipy.sparse import hstack

        if fit:
            return hstack([self.word.fit_transform(texts), self.char.fit_transform(texts)]).tocsr()
        return hstack([self.word.transform(texts), self.char.transform(texts)]).tocsr()

    def fit(self, texts: list[str], y: np.ndarray) -> TfidfModel:
        self.lr.fit(self._x(texts, fit=True), y)
        self.word.stop_words_ = None
        self.char.stop_words_ = None
        return self

    def decision_reference(self, texts: list[str]) -> np.ndarray:
        return self.lr.decision_function(self._x(texts))

    def _serving_parts(self):
        parts = getattr(self, "_parts", None)
        if parts is None:
            w = self.lr.coef_.ravel().astype(np.float64)
            n_word = len(self.word.vocabulary_)
            parts = [(self.word.build_analyzer(), self.word.vocabulary_, self.word.idf_.astype(np.float64), w[:n_word]),
                     (self.char.build_analyzer(), self.char.vocabulary_, self.char.idf_.astype(np.float64), w[n_word:])]
            self._parts = parts
        return parts

    def decision(self, texts: list[str]) -> np.ndarray:
        from collections import Counter

        b = float(self.lr.intercept_[0])
        out = np.empty(len(texts))
        for r, text in enumerate(texts):
            z = b
            for analyzer, vocab, idf, w in self._serving_parts():
                counts = Counter(analyzer(text))
                get = vocab.get
                idx = np.array([get(t, -1) for t in counts], dtype=np.int64)
                keep = idx >= 0
                if not keep.any():
                    continue
                idx = idx[keep]
                v = (1.0 + np.log(np.array(list(counts.values()), dtype=np.float64)[keep])) * idf[idx]
                norm = math.sqrt(float(v @ v))
                if norm:
                    z += float(v @ w[idx]) / norm
            out[r] = z
        return out

    def proba(self, texts: list[str]) -> np.ndarray:
        if self.platt is None:
            raise RuntimeError("model is not calibrated")
        a, b = self.platt
        return F.sigmoid(a * self.decision(texts) + b)

    def top_features(self, k: int = 25) -> dict[str, list[tuple[str, float]]]:
        names = np.concatenate([self.word.get_feature_names_out(), ["c:" + n for n in self.char.get_feature_names_out()]])
        coef = self.lr.coef_.ravel()
        order = np.argsort(coef)
        return {"fraud": [(names[i], float(coef[i])) for i in order[::-1][:k]],
                "legit": [(names[i], float(coef[i])) for i in order[:k]]}


def fit_platt(scores: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    from sklearn.linear_model import LogisticRegression

    lr = LogisticRegression(C=1e6, max_iter=1000).fit(np.asarray(scores).reshape(-1, 1), y)
    return float(lr.coef_[0, 0]), float(lr.intercept_[0])


def _fold_scores(texts: list[str], y: np.ndarray, folds: np.ndarray, k: int) -> dict[float, np.ndarray]:
    from sklearn.linear_model import LogisticRegression

    tr, va = np.flatnonzero(folds != k), np.flatnonzero(folds == k)
    m = TfidfModel()
    xtr = m._x([texts[i] for i in tr], fit=True)
    xva = m._x([texts[i] for i in va])
    out = {}
    for c in C_GRID:
        lr = LogisticRegression(C=c, class_weight="balanced", solver="liblinear", max_iter=2000).fit(xtr, y[tr])
        out[c] = lr.decision_function(xva)
    return out


def train_tfidf(out: Path | None) -> dict[str, Any]:
    from joblib import Parallel, delayed
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

    from labeler.data import load_split

    t0 = time.perf_counter()
    df = load_split("dev_train")
    y = F.labels_of(df)
    folds = F.cv_folds(y)
    texts = [F.model_text(p) for p in F.postings_of(df)]
    per_fold = Parallel(n_jobs=F.N_FOLDS)(delayed(_fold_scores)(texts, y, folds, k) for k in range(F.N_FOLDS))
    oof = {c: np.zeros(len(y)) for c in C_GRID}
    for k, scores in enumerate(per_fold):
        for c in C_GRID:
            oof[c][folds == k] = scores[c]
    grid = {str(c): {"oof_pr_auc": float(average_precision_score(y, oof[c])), "oof_roc_auc": float(roc_auc_score(y, oof[c]))}
            for c in C_GRID}
    best_c = max(C_GRID, key=lambda c: grid[str(c)]["oof_pr_auc"])
    a, b = fit_platt(oof[best_c], y)
    oof_p = F.sigmoid(a * oof[best_c] + b)
    pd.DataFrame({"job_id": df.job_id, "fold": folds, "fraudulent": y, "score": oof[best_c], "prob": oof_p}).to_parquet(OOF_PATH, index=False)

    model = TfidfModel(C=best_c).fit(texts, y)
    model.platt = (a, b)
    model.train_prior = float(y.mean())
    SERVE_PATH.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, SERVE_PATH, compress=3)
    summary = {
        "model": "tfidf", "C_grid": grid, "chosen_C": best_c, "platt": [a, b], "train_prior": model.train_prior,
        "oof": {"roc_auc": float(roc_auc_score(y, oof_p)), "pr_auc": float(average_precision_score(y, oof_p)),
                "brier": float(brier_score_loss(y, oof_p))},
        "n_features": {"word": len(model.word.vocabulary_), "char": len(model.char.vocabulary_)},
        "serving_file_bytes": SERVE_PATH.stat().st_size, "seconds": round(time.perf_counter() - t0, 1),
        "top_features": model.top_features(20),
    }
    text = json.dumps(summary, indent=2, ensure_ascii=False)
    print(text)
    if out:
        out.write_text(text + "\n")
    return summary


def load_tfidf(path: Path = SERVE_PATH) -> TfidfModel:
    return joblib.load(path)


def nearest_train_similarity(split: str) -> np.ndarray:
    from sklearn.feature_extraction.text import TfidfVectorizer

    from labeler.data import load_split

    train = [p.full_text() for p in F.postings_of(load_split("dev_train"))]
    query = [p.full_text() for p in F.postings_of(load_split(split))]
    vec = TfidfVectorizer(min_df=2, sublinear_tf=True, dtype=np.float32).fit(train)
    xtr, xq = vec.transform(train), vec.transform(query)
    return np.concatenate([(xq[s : s + 2000] @ xtr.T).max(axis=1).toarray().ravel() for s in range(0, xq.shape[0], 2000)])


def folds_report(out: Path | None = None) -> None:
    from sklearn.feature_extraction.text import TfidfVectorizer

    from labeler.data import load_split

    splits = {n: load_split(n) for n in ("dev_train", "dev_val", "fixed_eval")}
    tr = splits["dev_train"]
    folds = F.cv_folds(F.labels_of(tr))
    text = {n: [p.full_text() for p in F.postings_of(d)] for n, d in splits.items()}
    vec = TfidfVectorizer(min_df=2, sublinear_tf=True, dtype=np.float32).fit(text["dev_train"])
    xtr = vec.transform(text["dev_train"])

    def best_sim(xq, mask_fn) -> np.ndarray:
        best = np.zeros(xq.shape[0], dtype=np.float32)
        for s in range(0, xq.shape[0], 2000):
            sim = (xq[s : s + 2000] @ xtr.T).toarray()
            mask_fn(sim, s)
            best[s : s + 2000] = sim.max(1)
        return best

    def same_fold(sim: np.ndarray, start: int) -> None:
        rows = np.arange(start, start + sim.shape[0])
        sim[folds[rows][:, None] == folds[None, :]] = -1

    rows = []
    b = best_sim(xtr, same_fold)
    y = F.labels_of(tr)
    rows.append(("dev_train rows vs their other 4 folds", b, y))
    for n in ("dev_val", "fixed_eval"):
        rows.append((f"{n} vs dev_train", best_sim(vec.transform(text[n]), lambda s, i: None), F.labels_of(splits[n])))
    lines = ["| query rows | fraud: share with neighbour >= 0.9 | legit: share with neighbour >= 0.9 |", "|---|---|---|"]
    for name, best, labels in rows:
        lines.append(f"| {name} | {np.mean(best[labels == 1] >= 0.9):.2f} | {np.mean(best[labels == 0] >= 0.9):.2f} |")
    lines.append("")
    lines.append(f"fold sizes {np.bincount(folds).tolist()}, fraud per fold {np.bincount(folds, weights=y).astype(int).tolist()}")
    text = "\n".join(lines) + "\n"
    print(text)
    if out:
        out.write_text(text)
