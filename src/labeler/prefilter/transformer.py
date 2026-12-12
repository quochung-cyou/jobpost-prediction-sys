from __future__ import annotations

import json
import math
import os
import random
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from labeler import ARTIFACTS_DIR, REPO_ROOT
from labeler.prefilter import features as F

BASE_REPO = "sentence-transformers/all-MiniLM-L6-v2"
BASE_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
HF_CACHE = ARTIFACTS_DIR / "cache" / "hf"
WORK_DIR = ARTIFACTS_DIR / "models" / "prefilter" / "encoder"
MODELS_DIR = REPO_ROOT / "models"
SERVE_DIR = MODELS_DIR / "encoder"


def base_dir(repo: str = BASE_REPO, revision: str = BASE_REVISION) -> Path:
    return HF_CACHE / repo.replace("/", "__") / revision


def fetch(repo: str = BASE_REPO, revision: str = BASE_REVISION) -> Path:
    from huggingface_hub import snapshot_download

    out = base_dir(repo, revision)
    snapshot_download(
        repo_id=repo,
        revision=revision,
        local_dir=out,
        allow_patterns=["config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json",
                        "special_tokens_map.json", "vocab.txt", "README.md", "LICENSE"],
    )
    print(f"{repo}@{revision} -> {out}")
    for p in sorted(out.iterdir()):
        if p.is_file():
            print(f"  {p.name} {p.stat().st_size} bytes")
    return out


def load_tokenizer(path: Path):
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(path))
    tok.no_truncation()
    tok.no_padding()
    return tok


def build_model(base: Path, n_targets: int, dropout: float = 0.1):
    import torch
    from transformers import AutoModel

    class EncoderClassifier(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.encoder = AutoModel.from_pretrained(str(base))
            hidden = self.encoder.config.hidden_size
            self.dropout = torch.nn.Dropout(dropout)
            self.head = torch.nn.Linear(hidden, n_targets)

        def forward(self, input_ids, attention_mask):
            out = self.encoder(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
            mask = attention_mask.unsqueeze(-1).to(out.dtype)
            pooled = (out * mask).sum(1) / mask.sum(1).clamp(min=1.0)
            return self.head(self.dropout(pooled))

    return EncoderClassifier()


@dataclass
class TrainConfig:
    base_repo: str = BASE_REPO
    base_revision: str = BASE_REVISION
    target_cols: list[str] = field(default_factory=lambda: ["fraudulent"])
    targets_file: str | None = None
    max_len: int = 256
    epochs: int = 3
    batch_size: int = 16
    lr: float = 5e-5
    weight_decay: float = 0.01
    warmup_ratio: float = 0.06
    dropout: float = 0.1
    threads: int = 8
    seed: int = F.SEED
    holdout_fold: int = F.ENCODER_HOLDOUT_FOLD
    ckpt_every: int = 200
    eval_batch_size: int = 64
    max_steps: int | None = None
    neg_per_epoch: int | None = 3000
    freeze_word_embeddings: bool = True


def _tokenize_split(df: pd.DataFrame, tokenizer, max_len: int) -> list[list[int]]:
    return [F.encoder_ids(p, tokenizer, max_len) for p in F.postings_of(df)]


def _targets(df: pd.DataFrame, cfg: TrainConfig) -> np.ndarray:
    if cfg.targets_file:
        t = pd.read_parquet(cfg.targets_file)
        t["job_id"] = t["job_id"].astype(str)
        merged = df[["job_id"]].merge(t, on="job_id", how="left")
        if merged[cfg.target_cols].isna().any().any():
            raise ValueError(f"{cfg.targets_file} lacks targets for some training rows")
        return merged[cfg.target_cols].to_numpy(dtype=np.float32)
    return df[cfg.target_cols].to_numpy(dtype=np.float32)


def _batches(lengths: np.ndarray, batch_size: int, rng: np.random.Generator, bucket: int = 50) -> list[np.ndarray]:
    order = rng.permutation(len(lengths))
    out = []
    for i in range(0, len(order), batch_size * bucket):
        chunk = order[i : i + batch_size * bucket]
        chunk = chunk[np.argsort(lengths[chunk], kind="stable")]
        out += [chunk[j : j + batch_size] for j in range(0, len(chunk), batch_size)]
    rng.shuffle(out)
    return out


def _collate(seqs: list[list[int]], pad_id: int):
    import torch

    width = max(len(s) for s in seqs)
    ids = torch.full((len(seqs), width), pad_id, dtype=torch.long)
    mask = torch.zeros((len(seqs), width), dtype=torch.long)
    for i, s in enumerate(seqs):
        ids[i, : len(s)] = torch.tensor(s, dtype=torch.long)
        mask[i, : len(s)] = 1
    return ids, mask


def torch_logits(model, seqs: list[list[int]], pad_id: int, batch_size: int = 64) -> np.ndarray:
    import torch

    model.eval()
    order = np.argsort([len(s) for s in seqs], kind="stable")
    out = np.zeros((len(seqs), model.head.out_features), dtype=np.float32)
    with torch.inference_mode():
        for i in range(0, len(order), batch_size):
            idx = order[i : i + batch_size]
            ids, mask = _collate([seqs[j] for j in idx], pad_id)
            out[idx] = model(ids, mask).float().numpy()
    return out


class _Log:
    def __init__(self, path: Path | None) -> None:
        self.f = path.open("a") if path else None

    def __call__(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
        print(line, flush=True)
        if self.f:
            self.f.write(line + "\n")
            self.f.flush()


def train(cfg: TrainConfig, out_dir: Path, log_path: Path | None, resume: bool) -> Path:
    import torch
    from sklearn.metrics import average_precision_score, roc_auc_score

    from labeler.data import load_split

    torch.set_num_threads(cfg.threads)
    torch.manual_seed(cfg.seed)
    random.seed(cfg.seed)
    log = _Log(log_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = base_dir(cfg.base_repo, cfg.base_revision)
    if not (base / "model.safetensors").exists():
        fetch(cfg.base_repo, cfg.base_revision)
    tokenizer = load_tokenizer(base / "tokenizer.json")
    pad_id = tokenizer.token_to_id("[PAD]")

    df = load_split("dev_train")
    folds = F.cv_folds(F.labels_of(df))
    y = _targets(df, cfg)
    t0 = time.perf_counter()
    seqs = _tokenize_split(df, tokenizer, cfg.max_len)
    log(f"tokenized {len(seqs)} dev_train rows in {time.perf_counter() - t0:.1f}s; "
        f"mean len {np.mean([len(s) for s in seqs]):.1f}, share at cap {np.mean([len(s) == cfg.max_len for s in seqs]):.3f}")
    tr_all = np.flatnonzero(folds != cfg.holdout_fold)
    ho = np.flatnonzero(folds == cfg.holdout_fold)
    has_pos = y[tr_all].sum(1) > 0
    tr_pos, tr_neg = tr_all[has_pos], tr_all[~has_pos]
    n_neg = len(tr_neg) if cfg.neg_per_epoch is None else min(cfg.neg_per_epoch, len(tr_neg))

    def epoch_rows(epoch: int) -> np.ndarray:
        if n_neg == len(tr_neg):
            return tr_all
        neg = np.random.default_rng(cfg.seed + 1000 + epoch).choice(tr_neg, n_neg, replace=False)
        return np.sort(np.concatenate([tr_pos, neg]))

    sample = epoch_rows(0)
    pos = y[sample].sum(0)
    pos_weight = torch.tensor((len(sample) - pos) / np.maximum(pos, 1), dtype=torch.float32)
    log(f"config {json.dumps(asdict(cfg))}")
    log(f"training folds: {len(tr_all)} rows ({len(tr_pos)} with a positive target); per epoch {len(sample)} rows "
        f"(all positives + {n_neg} sampled negatives), holdout fold {cfg.holdout_fold} rows {len(ho)}; "
        f"pos_weight {pos_weight.tolist()}")

    model = build_model(base, len(cfg.target_cols), cfg.dropout)
    if cfg.freeze_word_embeddings:
        model.encoder.embeddings.word_embeddings.weight.requires_grad_(False)
    no_decay = ("bias", "LayerNorm.weight", "layer_norm", "norm")
    trainable = [(n, p) for n, p in model.named_parameters() if p.requires_grad]
    groups = [
        {"params": [p for n, p in trainable if not any(k in n for k in no_decay)], "weight_decay": cfg.weight_decay},
        {"params": [p for n, p in trainable if any(k in n for k in no_decay)], "weight_decay": 0.0},
    ]
    log(f"trainable parameters {sum(p.numel() for _, p in trainable):,} of {sum(p.numel() for p in model.parameters()):,}")
    opt = torch.optim.AdamW(groups, lr=cfg.lr)
    steps_per_epoch = math.ceil(len(sample) / cfg.batch_size)
    total = steps_per_epoch * cfg.epochs
    warm = max(1, int(cfg.warmup_ratio * total))
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min((s + 1) / warm, max(0.0, (total - s) / max(1, total - warm)))
    )
    loss_fn = torch.nn.BCEWithLogitsLoss(pos_weight=pos_weight)

    state = {"epoch": 0, "batch_in_epoch": 0, "step": 0}
    last = out_dir / "ckpt_last.pt"
    if resume and last.exists():
        ck = torch.load(last, map_location="cpu", weights_only=False)
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        sched.load_state_dict(ck["sched"])
        state = ck["state"]
        log(f"resumed from {last.name} at epoch {state['epoch']} batch {state['batch_in_epoch']} step {state['step']}")

    def save_last() -> None:
        tmp = last.with_suffix(".tmp")
        torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                    "state": state, "config": asdict(cfg)}, tmp)
        tmp.replace(last)

    while state["epoch"] < cfg.epochs:
        epoch = state["epoch"]
        tr = epoch_rows(epoch)
        lengths = np.array([len(seqs[i]) for i in tr])
        batches = _batches(lengths, cfg.batch_size, np.random.default_rng(cfg.seed + epoch))
        model.train()
        t_ep, running, n_seen = time.perf_counter(), 0.0, 0
        for b in range(state["batch_in_epoch"], len(batches)):
            idx = tr[batches[b]]
            ids, mask = _collate([seqs[i] for i in idx], pad_id)
            logits = model(ids, mask)
            loss = loss_fn(logits, torch.from_numpy(y[idx]))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_([p for _, p in trainable], 1.0)
            opt.step()
            sched.step()
            state["step"] += 1
            state["batch_in_epoch"] = b + 1
            running += float(loss.detach()) * len(idx)
            n_seen += len(idx)
            if state["step"] % 50 == 0:
                rate = n_seen / (time.perf_counter() - t_ep)
                eta = (len(batches) - b - 1) * cfg.batch_size / max(rate, 1e-9)
                log(f"epoch {epoch} batch {b + 1}/{len(batches)} step {state['step']} loss {running / n_seen:.4f} "
                    f"lr {sched.get_last_lr()[0]:.2e} {rate:.1f} rows/s, epoch eta {eta / 60:.1f} min")
            if state["step"] % cfg.ckpt_every == 0:
                save_last()
            if cfg.max_steps and state["step"] >= cfg.max_steps:
                log(f"max_steps {cfg.max_steps} reached; stopping (timing probe)")
                save_last()
                return out_dir
        logits = torch_logits(model, [seqs[i] for i in ho], pad_id, cfg.eval_batch_size)
        metrics = {}
        for k, col in enumerate(cfg.target_cols):
            yt = y[ho, k]
            if 0 < yt.sum() < len(yt):
                metrics[col] = {"roc_auc": float(roc_auc_score(yt, logits[:, k])),
                                "pr_auc": float(average_precision_score(yt, logits[:, k]))}
        torch.save({"model": model.state_dict(), "config": asdict(cfg), "epoch": epoch, "holdout": metrics},
                   out_dir / f"epoch_{epoch}.pt")
        log(f"epoch {epoch} done in {(time.perf_counter() - t_ep) / 60:.1f} min; holdout fold {cfg.holdout_fold}: {json.dumps(metrics)}")
        with (out_dir / "epochs.jsonl").open("a") as f:
            f.write(json.dumps({"epoch": epoch, "holdout": metrics, "step": state["step"]}) + "\n")
        state = {"epoch": epoch + 1, "batch_in_epoch": 0, "step": state["step"]}
        save_last()
    log("training finished")
    return out_dir


def best_epoch(work: Path, target: str = "fraudulent") -> tuple[Path, dict]:
    rows = [json.loads(line) for line in (work / "epochs.jsonl").read_text().splitlines() if line.strip()]
    best = {}
    for r in rows:
        best[r["epoch"]] = r
    pick = max(best.values(), key=lambda r: r["holdout"][target]["pr_auc"])
    return work / f"epoch_{pick['epoch']}.pt", pick


def load_checkpoint(ckpt: Path):
    import torch

    ck = torch.load(ckpt, map_location="cpu", weights_only=False)
    cfg = TrainConfig(**ck["config"])
    model = build_model(base_dir(cfg.base_repo, cfg.base_revision), len(cfg.target_cols), cfg.dropout)
    model.load_state_dict(ck["model"])
    model.eval()
    return model, cfg, ck


QUANT_VARIANTS: dict[str, dict[str, Any]] = {
    "qint8_pc_rr": {"weight_type": "QInt8", "per_channel": True, "reduce_range": True, "const_b_only": False},
    "qint8_pc_rr_constb": {"weight_type": "QInt8", "per_channel": True, "reduce_range": True, "const_b_only": True},
    "qint8_pc_constb": {"weight_type": "QInt8", "per_channel": True, "reduce_range": False, "const_b_only": True},
    "quint8_constb": {"weight_type": "QUInt8", "per_channel": False, "reduce_range": False, "const_b_only": True},
}
DEFAULT_QUANT = "qint8_pc_rr_constb"


def export_fp32(ckpt: Path, work: Path = WORK_DIR) -> Path:
    import torch
    from onnxruntime.quantization.shape_inference import quant_pre_process

    model, _, _ = load_checkpoint(ckpt)
    work.mkdir(parents=True, exist_ok=True)
    fp32 = work / "model.fp32.onnx"
    ids = torch.ones((2, 32), dtype=torch.long)
    mask = torch.ones((2, 32), dtype=torch.long)
    torch.onnx.export(
        model, (ids, mask), str(fp32), input_names=["input_ids", "attention_mask"], output_names=["logits"],
        dynamic_axes={"input_ids": {0: "batch", 1: "seq"}, "attention_mask": {0: "batch", 1: "seq"}, "logits": {0: "batch"}},
        opset_version=17, dynamo=False,
    )
    pre = work / "model.fp32.pre.onnx"
    quant_pre_process(str(fp32), str(pre), skip_symbolic_shape=True)
    return pre


def quantize(pre: Path, out: Path, variant: str) -> Path:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    v = QUANT_VARIANTS[variant]
    quantize_dynamic(str(pre), str(out), weight_type=getattr(QuantType, v["weight_type"]), per_channel=v["per_channel"],
                     reduce_range=v["reduce_range"], extra_options={"MatMulConstBOnly": v["const_b_only"]})
    return out


def quant_compare(ckpt: Path, rows: int, out: Path | None) -> dict:
    import torch

    from labeler.data import load_split

    torch.set_num_threads(8)
    pre = export_fp32(ckpt)
    model, cfg, _ = load_checkpoint(ckpt)
    tok = load_tokenizer(base_dir(cfg.base_repo, cfg.base_revision) / "tokenizer.json")
    df = load_split("dev_train")
    idx = np.flatnonzero(F.cv_folds(F.labels_of(df)) == cfg.holdout_fold)[:rows]
    seqs = [F.encoder_ids(p, tok, cfg.max_len) for p in F.postings_of(df.iloc[idx])]
    ref = torch_logits(model, seqs, tok.token_to_id("[PAD]"))[:, 0]
    res: dict[str, Any] = {"checkpoint": ckpt.name, "rows": len(seqs), "rows_from": f"dev_train fold {cfg.holdout_fold}", "variants": {}}
    scratch = WORK_DIR / "quant_compare"
    scratch.mkdir(parents=True, exist_ok=True)
    import onnxruntime as ort

    for name, spec in QUANT_VARIANTS.items():
        path = quantize(pre, scratch / f"{name}.onnx", name)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 8
        sess = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        got = np.zeros(len(seqs), dtype=np.float32)
        for i, s in enumerate(seqs):
            got[i] = sess.run(["logits"], {"input_ids": np.array([s], dtype=np.int64),
                                           "attention_mask": np.ones((1, len(s)), dtype=np.int64)})[0][0, 0]
        d = np.abs(got - ref)
        res["variants"][name] = {**spec, "bytes": path.stat().st_size, "max_abs_logit_diff": float(d.max()),
                                 "mean_abs_logit_diff": float(d.mean()), "p99_abs_logit_diff": float(np.percentile(d, 99))}
    text = json.dumps(res, indent=2)
    print(text)
    if out:
        out.write_text(text + "\n")
    return res


def export(ckpt: Path, out_dir: Path = SERVE_DIR, work: Path = WORK_DIR, variant: str = DEFAULT_QUANT) -> dict:
    import shutil

    _, cfg, ck = load_checkpoint(ckpt)
    out_dir.mkdir(parents=True, exist_ok=True)
    pre = export_fp32(ckpt, work)
    fp32 = work / "model.fp32.onnx"
    int8 = quantize(pre, out_dir / "model.int8.onnx", variant)
    shutil.copyfile(base_dir(cfg.base_repo, cfg.base_revision) / "tokenizer.json", out_dir / "tokenizer.json")
    meta_path = out_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    meta.update({
        "base_repo": cfg.base_repo, "base_revision": cfg.base_revision, "max_len": cfg.max_len,
        "target_cols": cfg.target_cols, "checkpoint": ckpt.name, "epoch": ck.get("epoch"),
        "holdout_fold": cfg.holdout_fold, "holdout_metrics_torch": ck.get("holdout"),
        "field_budgets": F.ENCODER_BUDGETS, "quantization": {"variant": variant, **QUANT_VARIANTS[variant]},
    })
    meta.pop("calibration", None)
    meta_path.write_text(json.dumps(meta, indent=2))
    print(f"exported {ckpt} -> {fp32} ({fp32.stat().st_size} B), {int8} ({int8.stat().st_size} B)")
    return meta


class OnnxEncoder:
    def __init__(self, model_dir: Path = SERVE_DIR, model_file: str = "model.int8.onnx", threads: int = 1) -> None:
        import onnxruntime as ort

        self.dir = Path(model_dir)
        self.meta = json.loads((self.dir / "meta.json").read_text())
        self.tokenizer = load_tokenizer(self.dir / "tokenizer.json")
        self.pad_id = self.tokenizer.token_to_id("[PAD]")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        path = self.dir / model_file if (self.dir / model_file).exists() else Path(model_file)
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])

    def ids(self, posting) -> list[int]:
        return F.encoder_ids(posting, self.tokenizer, self.meta["max_len"])

    def logits_ids(self, seqs: list[list[int]], batch_size: int = 1) -> np.ndarray:
        order = np.argsort([len(s) for s in seqs], kind="stable")
        out = None
        for i in range(0, len(order), batch_size):
            idx = order[i : i + batch_size]
            width = max(len(seqs[j]) for j in idx)
            ids = np.full((len(idx), width), self.pad_id, dtype=np.int64)
            mask = np.zeros((len(idx), width), dtype=np.int64)
            for r, j in enumerate(idx):
                ids[r, : len(seqs[j])] = seqs[j]
                mask[r, : len(seqs[j])] = 1
            res = self.session.run(["logits"], {"input_ids": ids, "attention_mask": mask})[0]
            if out is None:
                out = np.zeros((len(seqs), res.shape[1]), dtype=np.float32)
            out[idx] = res
        return out if out is not None else np.zeros((0, len(self.meta["target_cols"])), dtype=np.float32)

    def logit(self, posting) -> float:
        return float(self.logits_ids([self.ids(posting)], batch_size=1)[0, 0])

    def proba(self, posting) -> float:
        cal = self.meta["calibration"]
        return float(F.sigmoid(cal["a"] * self.logit(posting) + cal["b"]))


def split_logits(split: str, model_file: str = "model.int8.onnx", threads: int = 8, rows: np.ndarray | None = None) -> pd.DataFrame:
    from labeler.data import load_split

    df = load_split(split)
    if rows is not None:
        df = df.iloc[rows]
    enc = OnnxEncoder(SERVE_DIR, model_file=model_file, threads=threads)
    seqs = [enc.ids(p) for p in F.postings_of(df)]
    logits = enc.logits_ids(seqs)
    return pd.DataFrame({"job_id": df.job_id.to_numpy(), "fraudulent": df.fraudulent.to_numpy(), "logit": logits[:, 0]})


def holdout_logits_path() -> Path:
    return WORK_DIR / "holdout_logits.parquet"


def predict_holdout(threads: int = 8) -> pd.DataFrame:
    from labeler.data import load_split

    df = load_split("dev_train")
    meta = json.loads((SERVE_DIR / "meta.json").read_text())
    rows = np.flatnonzero(F.cv_folds(F.labels_of(df)) == meta["holdout_fold"])
    out = split_logits("dev_train", threads=threads, rows=rows)
    out.to_parquet(holdout_logits_path(), index=False)
    print(f"holdout logits: {len(out)} rows -> {holdout_logits_path()}")
    return out


def calibrate() -> dict:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score

    ho = pd.read_parquet(holdout_logits_path())
    lr = LogisticRegression(C=1e6, max_iter=1000).fit(ho[["logit"]].to_numpy(), ho.fraudulent.to_numpy())
    a, b = float(lr.coef_[0, 0]), float(lr.intercept_[0])
    p = F.sigmoid(a * ho.logit.to_numpy() + b)
    meta_path = SERVE_DIR / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["calibration"] = {
        "method": "platt", "a": a, "b": b, "fit_on": f"dev_train fold {meta['holdout_fold']} ({len(ho)} rows)",
        "train_prior": float(ho.fraudulent.mean()),
        "holdout_int8": {"roc_auc": float(roc_auc_score(ho.fraudulent, ho.logit)),
                         "pr_auc": float(average_precision_score(ho.fraudulent, ho.logit)),
                         "brier": float(brier_score_loss(ho.fraudulent, p))},
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta["calibration"], indent=2))
    return meta["calibration"]


def parity(ckpt: Path, split: str, out: Path | None) -> dict:
    import torch

    from labeler.data import load_split

    torch.set_num_threads(8)
    model, _, _ = load_checkpoint(ckpt)
    enc = OnnxEncoder(SERVE_DIR, threads=8)
    df = load_split(split)
    seqs = [enc.ids(p) for p in F.postings_of(df)]
    t = torch_logits(model, seqs, enc.pad_id)[:, 0]
    fp32 = OnnxEncoder(SERVE_DIR, model_file=str(WORK_DIR / "model.fp32.onnx"), threads=8).logits_ids(seqs)[:, 0]
    q8 = enc.logits_ids(seqs)[:, 0]
    cal = enc.meta["calibration"]
    prob = {k: F.sigmoid(cal["a"] * v + cal["b"]) for k, v in (("torch", t), ("onnx_fp32", fp32), ("onnx_int8", q8))}
    from sklearn.metrics import average_precision_score, roc_auc_score

    y = df.fraudulent.to_numpy()
    res: dict[str, Any] = {"split": split, "n": len(df), "checkpoint": ckpt.name}
    for k in ("onnx_fp32", "onnx_int8"):
        d = np.abs(prob[k] - prob["torch"])
        res[k] = {
            "max_abs_prob_diff": float(d.max()), "mean_abs_prob_diff": float(d.mean()),
            "max_abs_logit_diff": float(np.abs({"onnx_fp32": fp32, "onnx_int8": q8}[k] - t).max()),
            "flips_at_0.5": int(np.sum((prob[k] >= 0.5) != (prob["torch"] >= 0.5))),
        }
    for k, p in prob.items():
        res.setdefault("auc", {})[k] = {"roc_auc": float(roc_auc_score(y, p)), "pr_auc": float(average_precision_score(y, p))}
    text = json.dumps(res, indent=2)
    print(text)
    if out:
        out.write_text(text + "\n")
    return res


def latency(split: str, n: int, out: Path | None) -> dict:
    from labeler.data import load_split

    os.environ.setdefault("OMP_NUM_THREADS", "1")
    enc = OnnxEncoder(SERVE_DIR, threads=1)
    postings = F.postings_of(load_split(split))[:n]
    for p in postings[:10]:
        enc.proba(p)
    times = []
    for p in postings:
        t0 = time.perf_counter()
        enc.proba(p)
        times.append((time.perf_counter() - t0) * 1000)
    res = {"split": split, "n": len(times), "threads": 1, "p50_ms": float(np.percentile(times, 50)),
           "p95_ms": float(np.percentile(times, 95)), "mean_ms": float(np.mean(times)),
           "model_bytes": (SERVE_DIR / "model.int8.onnx").stat().st_size, "load_1min": os.getloadavg()[0]}
    text = json.dumps(res, indent=2)
    print(text)
    if out:
        out.write_text(text + "\n")
    return res
