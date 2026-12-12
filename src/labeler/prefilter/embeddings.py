from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from labeler import ARTIFACTS_DIR
from labeler.metrics import PROD_PREVALENCE
from labeler.prefilter import features as F
from labeler.prefilter import transformer as T

CACHE_DIR = ARTIFACTS_DIR / "cache" / "embeddings"
WORK_DIR = ARTIFACTS_DIR / "models" / "prefilter" / "embeddings"
SOURCES = ("base", "finetuned")
C_GRID = (0.25, 1.0, 4.0, 16.0, 64.0)
CHUNK = 512
MODELS = ("emb_lr_base", "emb_lr_ft", "stack_emb")
COMPARE = ("tfidf", "tabular", "transformer", "ensemble_fast", "ensemble_full")
BASELINE = "ensemble_fast"


def _encoder(source: str) -> tuple[Any, int, str]:
    if source == "base":
        from transformers import AutoModel

        enc = AutoModel.from_pretrained(str(T.base_dir()))
        max_len, ident = T.TrainConfig().max_len, f"{T.BASE_REPO}@{T.BASE_REVISION}"
    elif source == "finetuned":
        ckpt, info = T.best_epoch(T.WORK_DIR)
        model, cfg, _ = T.load_checkpoint(ckpt)
        enc, max_len = model.encoder, cfg.max_len
        ident = f"fine-tuned {ckpt.name}, held-out PR-AUC {info['holdout']['fraudulent']['pr_auc']:.3f}"
    else:
        raise ValueError(f"source must be one of {SOURCES}")
    enc.eval()
    return enc, max_len, ident


def pool(enc: Any, seqs: list[list[int]], pad_id: int, batch_size: int = 32) -> np.ndarray:
    import torch

    order = np.argsort([len(s) for s in seqs], kind="stable")
    out = np.zeros((len(seqs), enc.config.hidden_size), dtype=np.float32)
    with torch.inference_mode():
        for i in range(0, len(order), batch_size):
            idx = order[i : i + batch_size]
            ids, mask = T._collate([seqs[j] for j in idx], pad_id)
            h = enc(input_ids=ids, attention_mask=mask).last_hidden_state
            m = mask.unsqueeze(-1).to(h.dtype)
            v = (h * m).sum(1) / m.sum(1).clamp(min=1.0)
            out[idx] = torch.nn.functional.normalize(v, dim=1).numpy()
    return out


def _rows(source: str, split: str, df: pd.DataFrame) -> np.ndarray:
    if source == "finetuned" and split == "dev_train":
        return np.flatnonzero(F.cv_folds(F.labels_of(df)) == F.ENCODER_HOLDOUT_FOLD)
    return np.arange(len(df))


def embed(source: str, split: str, threads: int = 6) -> tuple[np.ndarray, np.ndarray]:
    import torch

    from labeler.data import load_split

    df = load_split(split)
    rows = _rows(source, split, df)
    ids = df.job_id.to_numpy()[rows]
    d = CACHE_DIR / f"{source}-{split}"
    d.mkdir(parents=True, exist_ok=True)
    chunks = [(k, rows[i : i + CHUNK]) for k, i in enumerate(range(0, len(rows), CHUNK))]
    todo = [(k, r) for k, r in chunks if not (d / f"chunk_{k:04d}.npy").exists()]
    if todo:
        torch.set_num_threads(threads)
        enc, max_len, ident = _encoder(source)
        tok = T.load_tokenizer(T.base_dir() / "tokenizer.json")
        pad_id = tok.token_to_id("[PAD]")
        postings = F.postings_of(df)
        (d / "meta.json").write_text(json.dumps({"source": source, "split": split, "model": ident, "max_len": max_len,
                                                 "rows": len(rows), "chunk": CHUNK}, indent=2))
        t0 = time.perf_counter()
        for n, (k, r) in enumerate(todo, 1):
            seqs = [F.encoder_ids(postings[i], tok, max_len) for i in r]
            np.save(d / f"chunk_{k:04d}.npy", pool(enc, seqs, pad_id))
            rate = sum(len(c) for _, c in todo[:n]) / (time.perf_counter() - t0)
            print(f"{source} {split}: chunk {k + 1}/{len(chunks)} ({rate:.1f} postings/s)", flush=True)
    x = np.concatenate([np.load(d / f"chunk_{k:04d}.npy") for k, _ in chunks])
    if len(x) != len(ids):
        raise RuntimeError(f"{d}: {len(x)} vectors for {len(ids)} rows (stale cache?)")
    return ids, x


def _lr_oof(x: np.ndarray, y: np.ndarray, folds: np.ndarray) -> tuple[float, np.ndarray, dict[str, float]]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score

    oof = {c: np.zeros(len(y)) for c in C_GRID}
    for k in np.unique(folds):
        tr, va = folds != k, folds == k
        for c in C_GRID:
            lr = LogisticRegression(C=c, class_weight="balanced", max_iter=5000).fit(x[tr], y[tr])
            oof[c][va] = lr.decision_function(x[va])
    grid = {str(c): float(average_precision_score(y, oof[c])) for c in C_GRID}
    best = max(C_GRID, key=lambda c: grid[str(c)])
    return best, oof[best], grid


def _fit_lr(x: np.ndarray, y: np.ndarray, folds: np.ndarray) -> tuple[dict[str, Any], np.ndarray]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score, roc_auc_score

    from labeler.prefilter.text_models import fit_platt

    c, oof, grid = _lr_oof(x, y, folds)
    a, b = fit_platt(oof, y)
    lr = LogisticRegression(C=c, class_weight="balanced", max_iter=5000).fit(x, y)
    prob = F.sigmoid(a * oof + b)
    model = {"coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]), "C": c, "platt": [a, b],
             "train_prior": float(y.mean()), "fit_rows": len(y), "fit_positives": int(y.sum()), "C_grid_oof_pr_auc": grid,
             "oof": {"pr_auc": float(average_precision_score(y, prob)), "roc_auc": float(roc_auc_score(y, prob))}}
    return model, prob


def _lr_prob(model: dict[str, Any], x: np.ndarray) -> np.ndarray:
    a, b = model["platt"]
    return F.sigmoid(a * (x @ np.asarray(model["coef"]) + model["intercept"]) + b)


def fit(out: Path | None) -> dict[str, Any]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score

    from labeler.data import load_split
    from labeler.prefilter.tabular import WORK_DIR as TAB_DIR
    from labeler.prefilter.text_models import OOF_PATH

    df = load_split("dev_train")
    y = F.labels_of(df)
    folds = F.cv_folds(y)
    res: dict[str, Any] = {}

    ids, x = embed("base", "dev_train")
    assert (ids == df.job_id.to_numpy()).all()
    res["emb_lr_base"], prob_base = _fit_lr(x, y, folds)
    res["emb_lr_base"]["fit_on"] = "dev_train, 5-fold OOF"

    ids4, x4 = embed("finetuned", "dev_train")
    rows4 = _rows("finetuned", "dev_train", df)
    assert (ids4 == df.job_id.to_numpy()[rows4]).all()
    y4 = y[rows4]
    res["emb_lr_ft"], _ = _fit_lr(x4, y4, F.cv_folds(y4))
    res["emb_lr_ft"]["fit_on"] = f"dev_train fold {F.ENCODER_HOLDOUT_FOLD} only (the fine-tuned encoder's held-out fold), 5-fold CV inside it"

    tf, tb = pd.read_parquet(OOF_PATH), pd.read_parquet(TAB_DIR / "oof_tabular.parquet")
    if not ((tf.job_id.to_numpy() == df.job_id.to_numpy()).all() and (tb.job_id.to_numpy() == df.job_id.to_numpy()).all()):
        raise RuntimeError("OOF files are not aligned with dev_train")
    inputs = {"tfidf": tf.prob.to_numpy(), "tabular": tb.prob.to_numpy(), "emb_lr_base": prob_base}
    stacks = {}
    for key, names in (("ensemble_fast_refit", ("tfidf", "tabular")), ("stack_emb", ("tfidf", "tabular", "emb_lr_base"))):
        z = np.column_stack([F.logit(inputs[n]) for n in names])
        lr = LogisticRegression(C=1e4, max_iter=2000).fit(z, y)
        stacks[key] = {"inputs": list(names), "coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]),
                       "in_sample_pr_auc_on_oof_rows": float(average_precision_score(y, lr.predict_proba(z)[:, 1]))}
    res["stack_emb"] = stacks["stack_emb"] | {"fit_on": "dev_train OOF logits, all folds (as ensemble_fast)",
                                              "train_prior": float(y.mean())}
    res["reference"] = {"ensemble_fast_refit": stacks["ensemble_fast_refit"],
                        "oof_pr_auc_alone": {n: float(average_precision_score(y, p)) for n, p in inputs.items()}}
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    (WORK_DIR / "models.json").write_text(json.dumps(res, indent=2))
    text = json.dumps(res | {"emb_lr_base": {k: v for k, v in res["emb_lr_base"].items() if k != "coef"},
                             "emb_lr_ft": {k: v for k, v in res["emb_lr_ft"].items() if k != "coef"}}, indent=2)
    print(text)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
    return res


def split_table(split: str) -> pd.DataFrame:
    from labeler.prefilter.ensemble import split_scores

    models = json.loads((WORK_DIR / "models.json").read_text())
    s = split_scores(split, encoder="on")
    for src, key in (("base", "emb_lr_base"), ("finetuned", "emb_lr_ft")):
        ids, x = embed(src, split)
        assert (ids == s.job_id.to_numpy()).all()
        s[key] = _lr_prob(models[key], x)
    st = models["stack_emb"]
    prior = st["train_prior"]
    z = np.column_stack(
        [F.logit(F.prior_shift(s[n].to_numpy(), PROD_PREVALENCE, prior)) if n != "emb_lr_base" else F.logit(s[n].to_numpy())
         for n in st["inputs"]]
    )
    s["stack_emb"] = F.sigmoid(z @ np.asarray(st["coef"]) + st["intercept"])
    return s


def _paired_delta(y: np.ndarray, a: np.ndarray, b: np.ndarray, fn, n: int = 1000, seed: int = 0) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    pos, neg = np.flatnonzero(y == 1), np.flatnonzero(y == 0)
    d = []
    for _ in range(n):
        idx = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        d.append(fn(y[idx], b[idx]) - fn(y[idx], a[idx]))
    return float(fn(y, b) - fn(y, a)), float(np.percentile(d, 2.5)), float(np.percentile(d, 97.5))


def evaluate(splits: list[str], reason: str | None, out: Path | None) -> str:
    from sklearn.metrics import average_precision_score, roc_auc_score

    from labeler.prefilter.ensemble import _best_f1_threshold, _bootstrap_ci, _ledger

    if "fixed_eval" in splits:
        _ledger("embeddings-eval", "emb_lr_base, emb_lr_ft, stack_emb vs served tier-0 models", reason)
    names = COMPARE + MODELS
    tables = {sp: split_table(sp) for sp in dict.fromkeys(["dev_val", *splits])}
    dv = tables["dev_val"]
    thr = {m: _best_f1_threshold(dv.fraudulent.to_numpy(), dv[m].to_numpy()) for m in names}
    lines = []
    for sp in splits:
        t = tables[sp]
        y = t.fraudulent.to_numpy()
        lines += [
            f"### {sp} ({len(t)} postings, {int(y.sum())} fraud)",
            "",
            f"| model | PR-AUC (95% CI) | ROC-AUC | ΔPR-AUC vs {BASELINE} (95% CI) | F1 at the dev_val-best threshold |",
            "|---|---|---|---|---|",
        ]
        base = t[BASELINE].to_numpy()
        for m in names:
            s = t[m].to_numpy()
            pr = average_precision_score(y, s)
            lo, hi = _bootstrap_ci(y, s, average_precision_score)
            d, dlo, dhi = _paired_delta(y, base, s, average_precision_score)
            pred = s >= thr[m][0]
            tp = int((pred & (y == 1)).sum())
            f1 = 2 * tp / (2 * tp + int((pred & (y == 0)).sum()) + int((~pred & (y == 1)).sum())) if tp else 0.0
            delta = "-" if m == BASELINE else f"{d:+.3f} ({dlo:+.3f}, {dhi:+.3f})"
            lines.append(f"| {m} | {pr:.3f} ({lo:.3f}–{hi:.3f}) | {roc_auc_score(y, s):.3f} | {delta} | {f1:.3f} |")
        lines.append("")
    text = "\n".join(lines)
    print(text)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
    return text
