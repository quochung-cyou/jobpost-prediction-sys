from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from labeler.schemas import Label

PROD_PREVALENCE = 866 / 17880
PRED_ORDER = (Label.VIOLATING, Label.NEEDS_REVIEW, Label.ALLOWED)


@dataclass
class Confusion:
    counts: dict[int, dict[str, int]]

    @classmethod
    def build(cls, gold: list[int], pred: list[Label | str]) -> Confusion:
        counts = {g: {p.value: 0 for p in PRED_ORDER} for g in (1, 0)}
        for g, p in zip(gold, pred, strict=True):
            counts[int(g)][Label(p).value] += 1
        return cls(counts)

    def cell(self, gold: int, pred: Label) -> int:
        return self.counts[gold][pred.value]

    def as_rows(self) -> list[list]:
        return [
            ["gold fraudulent", *(self.cell(1, p) for p in PRED_ORDER)],
            ["gold legitimate", *(self.cell(0, p) for p in PRED_ORDER)],
        ]


def _prf(tp: float, fp: float, fn: float) -> tuple[float, float, float]:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def binary_scores(gold: np.ndarray, pred: np.ndarray, mode: str) -> dict[str, float]:
    positive = {"flagged": (Label.VIOLATING, Label.NEEDS_REVIEW), "strict": (Label.VIOLATING,)}[mode]
    is_pos = np.isin(pred, [p.value for p in positive])
    tp = float(np.sum(is_pos & (gold == 1)))
    fp = float(np.sum(is_pos & (gold == 0)))
    fn = float(np.sum(~is_pos & (gold == 1)))
    p, r, f = _prf(tp, fp, fn)
    n_pos, n_neg = float(np.sum(gold == 1)), float(np.sum(gold == 0))
    w = ((1 - PROD_PREVALENCE) / PROD_PREVALENCE) * (n_pos / n_neg) if n_neg and n_pos else 1.0
    p_adj, _, f_adj = _prf(tp, fp * w, fn)
    tn = n_neg - fp
    accuracy = (tp + tn) / len(gold) if len(gold) else 0.0
    return {
        "precision": p,
        "recall": r,
        "f1": f,
        "precision_at_prod_prevalence": p_adj,
        "f1_at_prod_prevalence": f_adj,
        "accuracy": accuracy,
    }


def bootstrap_ci(gold: np.ndarray, pred: np.ndarray, mode: str, n: int = 2000, seed: int = 0) -> dict[str, list[float]]:
    rng = np.random.default_rng(seed)
    pos, neg = np.flatnonzero(gold == 1), np.flatnonzero(gold == 0)
    stats = {"precision": [], "recall": [], "f1": []}
    for _ in range(n):
        idx = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        s = binary_scores(gold[idx], pred[idx], mode)
        for k, values in stats.items():
            values.append(s[k])
    return {k: [float(np.percentile(v, 2.5)), float(np.percentile(v, 97.5))] for k, v in stats.items()}


def paired_bootstrap_delta(
    gold: np.ndarray, pred_a: np.ndarray, pred_b: np.ndarray, mode: str, metric: str = "f1", n: int = 2000, seed: int = 0
) -> dict[str, float]:
    rng = np.random.default_rng(seed)
    pos, neg = np.flatnonzero(gold == 1), np.flatnonzero(gold == 0)
    deltas = []
    for _ in range(n):
        idx = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        deltas.append(binary_scores(gold[idx], pred_b[idx], mode)[metric] - binary_scores(gold[idx], pred_a[idx], mode)[metric])
    d = np.array(deltas)
    point = binary_scores(gold, pred_b, mode)[metric] - binary_scores(gold, pred_a, mode)[metric]
    return {"delta": float(point), "ci_low": float(np.percentile(d, 2.5)), "ci_high": float(np.percentile(d, 97.5)), "p_b_better": float(np.mean(d > 0))}


def percentile(values: list[float], q: float) -> float:
    return float(np.percentile(np.asarray(values, dtype=float), q)) if values else 0.0


def summarize(gold: list[int], pred: list[str], costs: list[float], latencies_ms: list[float]) -> dict:
    g, p = np.asarray(gold, dtype=int), np.asarray([Label(x).value for x in pred])
    out = {
        "n": len(g),
        "n_fraud": int(g.sum()),
        "confusion": Confusion.build(list(g), list(p)).counts,
        "review_rate": float(np.mean(p == Label.NEEDS_REVIEW.value)),
        "review_rate_on_legit": float(np.mean(p[g == 0] == Label.NEEDS_REVIEW.value)) if (g == 0).any() else 0.0,
        "cost_usd_total": float(np.sum(costs)),
        "cost_usd_per_1k": float(np.mean(costs) * 1000) if costs else 0.0,
        "latency_ms_p50": percentile(latencies_ms, 50),
        "latency_ms_p95": percentile(latencies_ms, 95),
    }
    for mode in ("flagged", "strict"):
        out[mode] = binary_scores(g, p, mode) | {"ci95": bootstrap_ci(g, p, mode)}
    return out
