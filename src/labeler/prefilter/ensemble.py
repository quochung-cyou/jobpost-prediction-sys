from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from labeler import REPO_ROOT
from labeler.metrics import PROD_PREVALENCE
from labeler.policy import Policy
from labeler.prefilter import features as F
from labeler.prefilter.base import PrefilterOutput, Signal
from labeler.prefilter.rules import compile_pack
from labeler.schemas import Posting

MODELS_DIR = REPO_ROOT / "models"
MODEL_KEYS = ("tfidf", "tabular", "transformer", "ensemble_fast", "ensemble_full")
STACK_INPUTS = {"ensemble_fast": ("tfidf", "tabular"), "ensemble_full": ("tfidf", "tabular", "transformer")}
SIZE_BUDGET_BYTES = 60 * 1024 * 1024


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_manifest(models_dir: Path) -> dict[str, Any]:
    manifest = json.loads((models_dir / "MANIFEST.json").read_text())
    for rel, entry in manifest["files"].items():
        got = sha256_file(models_dir / rel)
        if got != entry["sha256"]:
            raise RuntimeError(f"models/{rel}: sha256 {got} does not match MANIFEST.json ({entry['sha256']})")
    return manifest


class TierZeroPrefilter:
    def __init__(self, models_dir: Path = MODELS_DIR, encoder: str = "auto", verify: bool = True, encoder_threads: int = 1) -> None:
        from labeler.prefilter.tabular import TabularModel
        from labeler.prefilter.text_models import load_tfidf

        t0 = time.perf_counter()
        self.dir = Path(models_dir)
        self.manifest = verify_manifest(self.dir) if verify else None
        self.tfidf = load_tfidf(self.dir / "tfidf.joblib")
        self.tabular = TabularModel(self.dir)
        self.ens = json.loads((self.dir / "ensemble.json").read_text())
        self.train_prior = float(self.ens["train_prior"])
        if encoder not in ("auto", "on", "off"):
            raise ValueError(f"encoder must be auto, on or off, got {encoder!r}")
        want = {"on": True, "off": False}.get(encoder, self.ens["default"] == "ensemble_full")
        self.encoder = None
        if want:
            if not (self.dir / "encoder" / "model.int8.onnx").exists() or "ensemble_full" not in self.ens["stackers"]:
                raise RuntimeError("the encoder is required (encoder=on or default ensemble_full) but models/encoder "
                                   "or the ensemble_full stacker is missing")
            from labeler.prefilter.transformer import OnnxEncoder

            self.encoder = OnnxEncoder(self.dir / "encoder", threads=encoder_threads)
        self.risk_key = "ensemble_full" if self.encoder is not None else "ensemble_fast"
        self.load_ms = (time.perf_counter() - t0) * 1000
        self.last_timings: dict[str, float] = {}

    def _stack(self, key: str, probs: dict[str, np.ndarray]) -> np.ndarray:
        st = self.ens["stackers"][key]
        z = sum(w * F.logit(probs[m]) for m, w in zip(st["inputs"], st["coef"], strict=True)) + st["intercept"]
        return F.sigmoid(z)

    def _to_served(self, p: np.ndarray | float) -> np.ndarray:
        return F.prior_shift(p, self.train_prior, PROD_PREVALENCE)

    def train_prior_scores(self, postings: list[Posting], pinned_signals: list[list[Signal]] | None = None,
                           encoder_logits: np.ndarray | None = None) -> dict[str, np.ndarray]:
        texts = [F.model_text(p) for p in postings]
        t = time.perf_counter()
        probs = {"tfidf": self.tfidf.proba(texts)}
        t1 = time.perf_counter()
        probs["tabular"] = self.tabular.proba(postings, probs["tfidf"], pinned_signals)
        t2 = time.perf_counter()
        self.last_timings.update({"tfidf_ms": (t1 - t) * 1000, "tabular_ms": (t2 - t1) * 1000})
        probs["ensemble_fast"] = self._stack("ensemble_fast", probs)
        if self.encoder is not None:
            if encoder_logits is None:
                encoder_logits = self.encoder.logits_ids([self.encoder.ids(p) for p in postings])[:, 0]
            cal = self.encoder.meta["calibration"]
            probs["transformer"] = F.sigmoid(cal["a"] * np.asarray(encoder_logits) + cal["b"])
            probs["ensemble_full"] = self._stack("ensemble_full", probs)
            self.last_timings["transformer_ms"] = (time.perf_counter() - t2) * 1000
        return probs

    def score_postings(self, postings: list[Posting]) -> pd.DataFrame:
        probs = self.train_prior_scores(postings)
        return pd.DataFrame({k: self._to_served(v) for k, v in probs.items()})

    def assess(self, posting: Posting, policy: Policy) -> PrefilterOutput:
        t0 = time.perf_counter()
        signals = compile_pack(policy).scan(posting)
        t1 = time.perf_counter()
        same_pack = policy.content_hash() == self.tabular.pack_hash
        pinned = [signals] if same_pack else None
        probs = self.train_prior_scores([posting], pinned)
        scores = {k: float(self._to_served(v[0])) for k, v in probs.items()}
        risk = scores[self.risk_key]
        scores["ensemble"] = risk
        latency = (time.perf_counter() - t0) * 1000
        self.last_timings.update({"rules_ms": (t1 - t0) * 1000, "total_ms": latency})
        return PrefilterOutput(risk=risk, model_scores=scores, signals=signals, latency_ms=latency)


_LOADED: dict[tuple[str, str], TierZeroPrefilter] = {}


def load_prefilter(models_dir: Path | str = MODELS_DIR, encoder: str = "auto") -> TierZeroPrefilter:
    key = (str(models_dir), encoder)
    if key not in _LOADED:
        _LOADED[key] = TierZeroPrefilter(Path(models_dir), encoder=encoder)
    return _LOADED[key]


def fit_ensemble(out: Path | None, default: str | None = None) -> dict[str, Any]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

    from labeler.prefilter.tabular import WORK_DIR
    from labeler.prefilter.text_models import OOF_PATH
    from labeler.prefilter.transformer import SERVE_DIR, holdout_logits_path

    tf = pd.read_parquet(OOF_PATH)
    tb = pd.read_parquet(WORK_DIR / "oof_tabular.parquet")
    df = tf[["job_id", "fold", "fraudulent"]].assign(tfidf=tf.prob.to_numpy(), tabular=tb.prob.to_numpy())
    if not (tf.job_id.to_numpy() == tb.job_id.to_numpy()).all():
        raise RuntimeError("OOF files are not aligned")
    enc_ready = holdout_logits_path().exists() and (SERVE_DIR / "meta.json").exists() and \
        "calibration" in json.loads((SERVE_DIR / "meta.json").read_text())
    if enc_ready:
        cal = json.loads((SERVE_DIR / "meta.json").read_text())["calibration"]
        ho = pd.read_parquet(holdout_logits_path())
        df = df.merge(ho[["job_id", "logit"]], on="job_id", how="left")
        df["transformer"] = F.sigmoid(cal["a"] * df.logit + cal["b"])
    path = MODELS_DIR / "ensemble.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    res: dict[str, Any] = {"train_prior": float(df.fraudulent.mean()), "production_prior": PROD_PREVALENCE, "stackers": {}}
    report: dict[str, Any] = {}
    for key, inputs in STACK_INPUTS.items():
        if "transformer" in inputs and not enc_ready:
            continue
        rows = df.dropna(subset=list(inputs))
        z = np.column_stack([F.logit(rows[m].to_numpy()) for m in inputs])
        y = rows.fraudulent.to_numpy()
        lr = LogisticRegression(C=1e4, max_iter=2000).fit(z, y)
        p = lr.predict_proba(z)[:, 1]
        res["stackers"][key] = {"inputs": list(inputs), "coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]),
                                "fit_rows": len(rows), "fit_positives": int(y.sum()),
                                "fit_on": "dev_train OOF" + (" fold 4 (encoder held-out fold)" if "transformer" in inputs else ", all folds")}
        report[key] = {"in_sample_on_fit_rows": {"roc_auc": float(roc_auc_score(y, p)), "pr_auc": float(average_precision_score(y, p)),
                                                 "brier": float(brier_score_loss(y, p))}}
        for m in inputs:
            report[key][f"{m}_alone_pr_auc"] = float(average_precision_score(y, rows[m]))
    res["default"] = default or old.get("default") or ("ensemble_full" if "ensemble_full" in res["stackers"] else "ensemble_fast")
    if res["default"] not in res["stackers"]:
        raise SystemExit(f"default {res['default']} has no stacker (encoder not calibrated yet?)")
    res["default_reason"] = old.get("default_reason", "") if not default else ""
    path.write_text(json.dumps(res, indent=2))
    summary = {"ensemble": res, "fit_report": report}
    text = json.dumps(summary, indent=2)
    print(text)
    if out:
        out.write_text(text + "\n")
    return summary


def set_default(variant: str, reason: str) -> None:
    path = MODELS_DIR / "ensemble.json"
    ens = json.loads(path.read_text())
    if variant not in ens["stackers"]:
        raise SystemExit(f"no stacker {variant}")
    ens["default"], ens["default_reason"] = variant, reason
    path.write_text(json.dumps(ens, indent=2))
    print(f"default risk = {variant}: {reason}")


def package() -> dict[str, Any]:
    from labeler.data import CSV_SHA256, HF_REPO, HF_REVISION

    files = sorted(p for p in MODELS_DIR.rglob("*") if p.is_file() and p.name != "MANIFEST.json")
    entries = {str(p.relative_to(MODELS_DIR)): {"sha256": sha256_file(p), "bytes": p.stat().st_size} for p in files}
    total = sum(e["bytes"] for e in entries.values())
    tab = json.loads((MODELS_DIR / "tabular_meta.json").read_text())
    enc_meta_path = MODELS_DIR / "encoder" / "meta.json"
    enc = json.loads(enc_meta_path.read_text()) if enc_meta_path.exists() else None
    manifest = {
        "created_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "training_data": {"dataset": HF_REPO, "revision": HF_REVISION, "csv_sha256": CSV_SHA256, "split": "dev_train",
                          "rows": 17080, "fraudulent": 666},
        "feature_pack": {"version": tab["feature_pack"]["version"],
                         "content_hash": Policy.model_validate(tab["feature_pack"]).content_hash()},
        "encoder_base": {"repo": enc["base_repo"], "revision": enc["base_revision"]} if enc else None,
        "total_bytes": total, "budget_bytes": SIZE_BUDGET_BYTES, "files": entries,
    }
    if total > SIZE_BUDGET_BYTES:
        raise SystemExit(f"models/ is {total} bytes, over the {SIZE_BUDGET_BYTES} budget")
    (MODELS_DIR / "MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({k: v for k, v in manifest.items() if k != "files"}, indent=2))
    for rel, e in entries.items():
        print(f"  {rel}: {e['bytes']:,} B")
    return manifest


def encoder_available(models_dir: Path = MODELS_DIR) -> bool:
    ens_path = models_dir / "ensemble.json"
    return (models_dir / "encoder" / "model.int8.onnx").exists() and ens_path.exists() and \
        "ensemble_full" in json.loads(ens_path.read_text())["stackers"]


def split_scores(split: str, encoder: str | None = None) -> pd.DataFrame:
    from labeler.data import load_split
    from labeler.policy import load_policy
    from labeler.prefilter.tabular import WORK_DIR, TabularModel

    df = load_split(split)
    postings = F.postings_of(df)
    encoder = encoder or ("on" if encoder_available() else "off")
    pre = TierZeroPrefilter(MODELS_DIR, encoder=encoder, encoder_threads=8)
    out = pre.score_postings(postings)
    notext = TabularModel(WORK_DIR, "tabular_notext")
    out["tabular_notext"] = pre._to_served(notext.proba(postings))
    policy = load_policy("v1")
    pack = compile_pack(policy)
    rules_label = [policy.label_for_sections({s.section for s in pack.scan(p)}) for p in postings]
    out["rules"] = [{"ALLOWED": 0.0, "NEEDS_REVIEW": 1.0, "VIOLATING": 2.0}[lab.value] for lab in rules_label]
    out.insert(0, "job_id", df.job_id.to_numpy())
    out.insert(1, "fraudulent", df.fraudulent.to_numpy())
    return out


def ece(y: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1]), 0, bins - 1)
    total = 0.0
    for b in range(bins):
        m = idx == b
        if m.any():
            total += m.mean() * abs(p[m].mean() - y[m].mean())
    return float(total)


def _bootstrap_ci(y: np.ndarray, s: np.ndarray, fn, n: int = 1000, seed: int = 0) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    pos, neg = np.flatnonzero(y == 1), np.flatnonzero(y == 0)
    vals = []
    for _ in range(n):
        idx = np.concatenate([rng.choice(pos, len(pos)), rng.choice(neg, len(neg))])
        vals.append(fn(y[idx], s[idx]))
    return float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))


def _ledger(run: str, engine: str, reason: str | None) -> None:
    from labeler.evaluate import RUNS_DIR, git_sha

    if not reason:
        raise SystemExit("fixed_eval needs --reason (logged in runs/fixed_eval/LEDGER.md)")
    ledger = RUNS_DIR / "fixed_eval" / "LEDGER.md"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    if not ledger.exists():
        ledger.write_text("# Looks at the fixed evaluation set\n\n| when (UTC) | run | engine | git | reason |\n|---|---|---|---|---|\n")
    with ledger.open("a") as f:
        f.write(f"| {dt.datetime.now(dt.UTC).isoformat(timespec='seconds')} | {run} | {engine} | {git_sha()} | {reason} |\n")


REPORT_ROWS = (
    ("rules", "rules baseline (label as ordinal 0/1/2)"),
    ("tfidf", "TF-IDF word+char, logistic regression"),
    ("tabular_notext", "LightGBM, metadata + engineered + rule hits"),
    ("tabular", "LightGBM, + stacked TF-IDF OOF score"),
    ("transformer", "MiniLM-L6 fine-tuned, ONNX int8"),
    ("ensemble_fast", "stack: tfidf + tabular"),
    ("ensemble_full", "stack: tfidf + tabular + transformer"),
)


def report(splits: list[str], reason: str | None, out: Path) -> str:
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

    if "fixed_eval" in splits:
        _ledger("prefilter-report", "labeler prefilter report", reason)
    scored = {s: split_scores(s) for s in splits}
    head = "| model | " + " | ".join(f"{s} ROC-AUC | {s} PR-AUC (95% CI) | {s} Brier | {s} ECE" for s in splits) + " |"
    lines = [head, "|---|" + "---|" * (4 * len(splits))]
    for key, desc in REPORT_ROWS:
        cells = []
        for s in splits:
            d = scored[s]
            if key not in d:
                cells += ["n/a"] * 4
                continue
            y, p = d.fraudulent.to_numpy(), d[key].to_numpy()
            lo, hi = _bootstrap_ci(y, p, average_precision_score)
            cells += [f"{roc_auc_score(y, p):.3f}", f"{average_precision_score(y, p):.3f} ({lo:.3f}-{hi:.3f})"]
            if key == "rules":
                cells += ["n/a", "n/a"]
            else:
                pm = F.prior_shift(p, PROD_PREVALENCE, float(y.mean()))
                cells += [f"{brier_score_loss(y, pm):.3f}", f"{ece(y, pm):.3f}"]
        lines.append(f"| {key}: {desc} | " + " | ".join(cells) + " |")
    note = (
        "\nBrier and ECE (10 equal-width bins) use served probabilities re-expressed at each split's prevalence "
        "(prior-matched; the served scale is the 4.84% production prior). PR-AUC CI: stratified bootstrap, 1,000 "
        "resamples. The rules row scores the rules engine's label as an ordinal (ALLOWED 0, NEEDS_REVIEW 1, "
        "VIOLATING 2); it has no probability. n = 400 per split (100 fraud).\n"
    )
    from labeler.prefilter.text_models import nearest_train_similarity

    novel = {s: nearest_train_similarity(s) < 0.9 for s in splits}
    sub_head = "| model | " + " | ".join(
        f"{s} novel ({int((scored[s].fraudulent.to_numpy() == 1)[novel[s]].sum())} fraud / "
        f"{int((scored[s].fraudulent.to_numpy() == 0)[novel[s]].sum())} legit) ROC-AUC | PR-AUC" for s in splits) + " |"
    sub = [sub_head, "|---|" + "---|" * (2 * len(splits))]
    for key, desc in REPORT_ROWS:
        cells = []
        for s in splits:
            d = scored[s]
            if key not in d:
                cells += ["n/a"] * 2
                continue
            m = novel[s]
            y, p = d.fraudulent.to_numpy()[m], d[key].to_numpy()[m]
            cells += [f"{roc_auc_score(y, p):.3f}", f"{average_precision_score(y, p):.3f}"]
        sub.append(f"| {key} | " + " | ".join(cells) + " |")
    note2 = ("\nNovel = no dev_train posting at word TF-IDF cosine >= 0.9 (the near-duplicate measure of "
             "`labeler data profile`). PR-AUC on a subset depends on its fraud share, so compare models within a column, "
             "not across tables.\n")
    text = ("# Tier-0 models, threshold-free metrics\n\n" + "\n".join(lines) + "\n" + note
            + "\n## Postings without a near-duplicate in dev_train\n\n" + "\n".join(sub) + "\n" + note2)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    for s, d in scored.items():
        d.to_parquet(REPO_ROOT / "artifacts" / "models" / "prefilter" / f"scores_{s}.parquet", index=False)
    print(text)
    return text


def _best_f1_threshold(y: np.ndarray, s: np.ndarray) -> tuple[float, float]:
    best = (0.0, 1.0)
    for t in np.unique(s):
        pred = s >= t
        tp = float((pred & (y == 1)).sum())
        fp = float((pred & (y == 0)).sum())
        fn = float((~pred & (y == 1)).sum())
        f1 = 2 * tp / (2 * tp + fp + fn) if tp else 0.0
        if f1 > best[0]:
            best = (f1, float(t))
    return best[1], best[0]


def _recall_threshold(y: np.ndarray, s: np.ndarray, recall: float) -> float:
    fraud = np.sort(s[y == 1])[::-1]
    k = max(1, math.ceil(recall * len(fraud)))
    return float(fraud[k - 1])


def choose_thresholds(recall_target: float, out: Path) -> dict[str, Any]:
    d = split_scores("dev_val")
    y = d.fraudulent.to_numpy()
    res: dict[str, Any] = {"split": "dev_val", "recall_target": recall_target, "scale": "served (P(fraud) at 4.84% prior)", "models": {}}
    for key in MODEL_KEYS:
        if key not in d:
            continue
        s = d[key].to_numpy()
        t_high, f1 = _best_f1_threshold(y, s)
        t_low = min(_recall_threshold(y, s, recall_target), t_high)
        res["models"][key] = {"t_low": t_low, "t_high": t_high, "dev_val_f1_strict_at_t_high": f1,
                              "dev_val_recall_flagged": float((s[y == 1] >= t_low).mean()),
                              "dev_val_review_share": float(((s >= t_low) & (s < t_high)).mean())}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2) + "\n")
    print(json.dumps(res, indent=2))
    for key, m in res["models"].items():
        model, enc = (key, "on" if key == "transformer" else "off")
        if key.startswith("ensemble"):
            model, enc = "ensemble", ("on" if key == "ensemble_full" else "off")
        kw = json.dumps({"model": model, "encoder": enc, "t_low": m["t_low"], "t_high": m["t_high"]})
        print(f"uv run labeler evaluate run --engine labeler.prefilter.engines:build_classifier_engine --engine-kwargs '{kw}' "
              f"--split dev_val --run-name tier0-{key}")
    return res


def router_points(model: str, losses: list[float], check_split: str | None, reason: str | None, out: Path) -> str:
    if check_split:
        _ledger(f"prefilter-router-{model}", "labeler prefilter router", reason)
    keys = [model] if model != "ensemble" else ["ensemble_fast", "ensemble_full"]
    dv = split_scores("dev_val")
    ck = split_scores(check_split) if check_split else None
    pi = PROD_PREVALENCE
    lines = ["| model | recall-loss budget | threshold (served risk) | dev_val frauds below | dev_val share below | "
             "dev_val share below @4.84% prior |" + (f" {check_split} frauds below | {check_split} recall loss | "
                                                     f"{check_split} share below @4.84% prior |" if ck is not None else ""),
             "|---|---|---|---|---|---|" + ("---|---|---|" if ck is not None else "")]
    res: dict[str, Any] = {}
    for key in keys:
        if key not in dv:
            continue
        y, s = dv.fraudulent.to_numpy(), dv[key].to_numpy()
        fraud = np.sort(s[y == 1])
        for loss in losses:
            k = math.floor(loss * len(fraud) + 1e-9)
            tau = float(fraud[k])
            below = s < tau
            fnr = float(below[y == 1].mean())
            tnr = float(below[y == 0].mean())
            row = (f"| {key} | {loss:.0%} | {tau:.5f} | {int(below[y == 1].sum())} / {int((y == 1).sum())} | {below.mean():.1%} | "
                   f"{pi * fnr + (1 - pi) * tnr:.1%} |")
            entry = {"threshold": tau, "dev_val_fnr": fnr, "dev_val_tnr": tnr, "dev_val_prod_share": pi * fnr + (1 - pi) * tnr}
            if ck is not None:
                yc, sc = ck.fraudulent.to_numpy(), ck[key].to_numpy()
                bc = sc < tau
                fnr_c, tnr_c = float(bc[yc == 1].mean()), float(bc[yc == 0].mean())
                row += f" {int(bc[yc == 1].sum())} / {int((yc == 1).sum())} | {fnr_c:.1%} | {pi * fnr_c + (1 - pi) * tnr_c:.1%} |"
                entry.update({f"{check_split}_fnr": fnr_c, f"{check_split}_prod_share": pi * fnr_c + (1 - pi) * tnr_c})
            lines.append(row)
            res.setdefault(key, {})[f"{loss:.2f}"] = entry
    text = ("# Router operating points (thresholds chosen on dev_val)\n\n" + "\n".join(lines) + "\n\n"
            "Share below = traffic the router may send past the LLM as low risk. With 100 frauds in dev_val a 1% budget "
            "allows exactly one missed fraud, so the 1% point is coarse; the fixed_eval columns (if present) apply the "
            "dev_val thresholds unchanged.\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    out.with_suffix(".json").write_text(json.dumps(res, indent=2) + "\n")
    print(text)
    return text


def latency_report(n: int, encoder: str, out: Path | None) -> dict[str, Any]:
    from labeler.data import load_split
    from labeler.policy import load_policy

    os.environ.setdefault("OMP_NUM_THREADS", "1")
    policy = load_policy("v1")
    postings = F.postings_of(load_split("dev_val"))[:n]
    res: dict[str, Any] = {"n": len(postings), "threads": 1, "load_1min_at_start": os.getloadavg()[0], "modes": {}}
    modes = (("off", "on") if encoder_available() else ("off",)) if encoder == "auto" else (encoder,)
    for mode in modes:
        t0 = time.perf_counter()
        pre = TierZeroPrefilter(MODELS_DIR, encoder=mode)
        load_ms = (time.perf_counter() - t0) * 1000
        for p in postings[:10]:
            pre.assess(p, policy)
        stages: dict[str, list[float]] = {}
        for p in postings:
            pre.assess(p, policy)
            for k, v in pre.last_timings.items():
                stages.setdefault(k, []).append(v)
        res["modes"][f"encoder_{mode}"] = {
            "load_ms_with_sha256_check": load_ms,
            **{f"{k}_p50": float(np.percentile(v, 50)) for k, v in stages.items()},
            **{f"{k}_p95": float(np.percentile(v, 95)) for k, v in stages.items()},
        }
    res["load_1min_at_end"] = os.getloadavg()[0]
    text = json.dumps(res, indent=2)
    print(text)
    if out:
        out.write_text(text + "\n")
    return res
