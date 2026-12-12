from __future__ import annotations

import argparse
import json
from pathlib import Path


def _encoder(args: argparse.Namespace) -> None:
    from labeler.prefilter import transformer as T

    if args.enc_cmd == "fetch":
        T.fetch(args.repo, args.revision)
    elif args.enc_cmd == "train":
        cfg = T.TrainConfig(
            max_len=args.max_len, epochs=args.epochs, batch_size=args.batch_size, lr=args.lr, threads=args.threads,
            max_steps=args.max_steps, target_cols=args.target_cols.split(","), targets_file=args.targets_file,
            neg_per_epoch=None if args.neg_per_epoch == "all" else int(args.neg_per_epoch),
        )
        T.train(cfg, Path(args.out), Path(args.log) if args.log else None, args.resume)
    elif args.enc_cmd == "export":
        ckpt = Path(args.checkpoint) if args.checkpoint else T.best_epoch(Path(args.work))[0]
        T.export(ckpt, out_dir=Path(args.out_dir) if args.out_dir else T.SERVE_DIR, work=Path(args.work), variant=args.quant)
    elif args.enc_cmd == "quant-compare":
        ckpt = Path(args.checkpoint) if args.checkpoint else T.best_epoch(T.WORK_DIR)[0]
        T.quant_compare(ckpt, args.rows, Path(args.out) if args.out else None)
    elif args.enc_cmd == "predict-holdout":
        T.predict_holdout(args.threads)
    elif args.enc_cmd == "calibrate":
        T.calibrate()
    elif args.enc_cmd == "parity":
        ckpt = Path(args.checkpoint) if args.checkpoint else T.best_epoch(T.WORK_DIR)[0]
        T.parity(ckpt, args.split, Path(args.out) if args.out else None)
    elif args.enc_cmd == "latency":
        T.latency(args.split, args.n, Path(args.out) if args.out else None)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler prefilter")
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("hints-report", help="per-hint hit rates on fraud vs legit and precision")
    h.add_argument("--policy", default="v1")
    h.add_argument("--split", default="dev_train", choices=("dev_train",))
    h.add_argument("--examples", type=int, default=6, help="most frequent matched strings per hint and class")
    h.add_argument("--out", help="write the report (markdown) here as well")

    hd = sub.add_parser("hints-discover", help="candidate hint phrases by log-odds fraud vs legit (dev_train)")
    hd.add_argument("--min-fraud-docs", type=int, default=8)
    hd.add_argument("--top", type=int, default=150)
    hd.add_argument("--grep", default=None)
    hd.add_argument("--out", default=None)

    fo = sub.add_parser("folds", help="CV folds on dev_train and near-duplicate shares across folds and splits")
    fo.add_argument("--out", default=None)

    t = sub.add_parser("tfidf", help="TF-IDF + logistic regression")
    t.add_argument("tf_cmd", choices=("train",))
    t.add_argument("--out", help="write the training summary (json) here")

    tb = sub.add_parser("tabular", help="LightGBM on metadata + engineered features")
    tb.add_argument("tab_cmd", choices=("train",))
    tb.add_argument("--out", help="write the training summary (json) here")

    en = sub.add_parser("ensemble", help="stacked risk over the per-model calibrated scores")
    en.add_argument("ens_cmd", choices=("fit", "set-default"))
    en.add_argument("--variant", choices=("ensemble_fast", "ensemble_full"), help="set-default: which stack is the served risk")
    en.add_argument("--reason", help="set-default: why (recorded in models/ensemble.json)")
    en.add_argument("--out", help="write the fit summary (json) here")

    e = sub.add_parser("encoder", help="small transformer: fetch, train, export, parity, latency")
    esub = e.add_subparsers(dest="enc_cmd", required=True)
    f = esub.add_parser("fetch")
    f.add_argument("--repo", default=None)
    f.add_argument("--revision", default=None)
    tr = esub.add_parser("train")
    tr.add_argument("--out", default=None)
    tr.add_argument("--log", default=None)
    tr.add_argument("--resume", action="store_true")
    tr.add_argument("--max-len", type=int, default=256)
    tr.add_argument("--epochs", type=int, default=3)
    tr.add_argument("--batch-size", type=int, default=16)
    tr.add_argument("--lr", type=float, default=5e-5)
    tr.add_argument("--threads", type=int, default=8)
    tr.add_argument("--max-steps", type=int, default=None)
    tr.add_argument("--neg-per-epoch", default="3000", help="negatives sampled per epoch, or 'all'")
    tr.add_argument("--target-cols", default="fraudulent")
    tr.add_argument("--targets-file", default=None)
    ex = esub.add_parser("export")
    ex.add_argument("--checkpoint", default=None, help="default: best epoch by held-out PR-AUC")
    ex.add_argument("--work", default=None, help="scratch dir for the fp32 graph (default artifacts/.../encoder)")
    ex.add_argument("--out-dir", default=None, help="serving dir (default models/encoder); a scratch dir for a dry run")
    ex.add_argument("--quant", default="qint8_pc_rr_constb", help="int8 variant (see transformer.QUANT_VARIANTS)")
    qc = esub.add_parser("quant-compare", help="int8 variants vs torch on held-out dev_train rows")
    qc.add_argument("--checkpoint", default=None)
    qc.add_argument("--rows", type=int, default=300)
    qc.add_argument("--out", default=None)
    ph = esub.add_parser("predict-holdout")
    ph.add_argument("--threads", type=int, default=8)
    esub.add_parser("calibrate")
    pa = esub.add_parser("parity")
    pa.add_argument("--checkpoint", default=None)
    pa.add_argument("--split", default="dev_val", choices=("dev_val", "dev_train"))
    pa.add_argument("--out", default=None)
    la = esub.add_parser("latency")
    la.add_argument("--split", default="dev_val", choices=("dev_val", "dev_train"))
    la.add_argument("--n", type=int, default=400)
    la.add_argument("--out", default=None)

    em = sub.add_parser("embeddings", help="frozen MiniLM vectors + light classifiers (the embedding route)")
    emsub = em.add_subparsers(dest="emb_cmd", required=True)
    eme = emsub.add_parser("embed", help="compute and cache the vectors of one split")
    eme.add_argument("--source", choices=("base", "finetuned"), required=True)
    eme.add_argument("--split", choices=("dev_train", "dev_val", "fixed_eval"), required=True)
    eme.add_argument("--threads", type=int, default=6)
    emf = emsub.add_parser("fit", help="OOF-fit the embedding classifiers and the stack on dev_train")
    emf.add_argument("--out", default=None)
    emv = emsub.add_parser("compare", help="compare with the served tier-0 models (thresholds from dev_val)")
    emv.add_argument("--splits", nargs="+", default=["dev_val"], choices=("dev_val", "fixed_eval"))
    emv.add_argument("--reason", default=None, help="required with fixed_eval (logged in the ledger)")
    emv.add_argument("--out", default=None)

    sub.add_parser("package", help="write models/MANIFEST.json (sha256 per serving file)")

    th = sub.add_parser("thresholds", help="3-way thresholds per model, chosen on dev_val")
    th.add_argument("--recall-target", type=float, default=0.95)
    th.add_argument("--out", default="experiments/02_classical/thresholds.json")

    r = sub.add_parser("report", help="threshold-free metrics per model (ROC-AUC, PR-AUC, Brier, ECE)")
    r.add_argument("--splits", default="dev_val", help="comma list of dev_val, fixed_eval")
    r.add_argument("--reason", help="required when fixed_eval is included (logged in runs/fixed_eval/LEDGER.md)")
    r.add_argument("--out", default="experiments/02_classical/report.md")

    ro = sub.add_parser("router", help="low-risk routing operating points for the ensemble risk")
    ro.add_argument("--losses", default="0.01,0.02,0.05")
    ro.add_argument("--model", default="ensemble")
    ro.add_argument("--check-split", default=None, choices=(None, "fixed_eval"),
                    help="also apply the dev_val thresholds to fixed_eval (needs --reason)")
    ro.add_argument("--reason")
    ro.add_argument("--out", default="experiments/02_classical/router.md")

    lat = sub.add_parser("latency", help="assess() latency p50/p95 on dev_val postings")
    lat.add_argument("--n", type=int, default=400)
    lat.add_argument("--encoder", choices=("auto", "on", "off"), default="auto")
    lat.add_argument("--out", default=None)

    a = sub.add_parser("assess", help="run the pre-filter on one posting")
    a.add_argument("--job-id", required=True)
    a.add_argument("--split", default="dev_val", choices=("dev_train", "dev_val"))
    a.add_argument("--policy", default="v1")

    args = ap.parse_args(argv)

    if args.cmd == "hints-report":
        from labeler.prefilter.rules import hints_report

        hints_report(args.policy, args.split, args.examples, Path(args.out) if args.out else None)
    elif args.cmd == "hints-discover":
        from labeler.prefilter.rules import hints_discover

        hints_discover(args.min_fraud_docs, args.top, args.grep, Path(args.out) if args.out else None)
    elif args.cmd == "folds":
        from labeler.prefilter.text_models import folds_report

        folds_report(Path(args.out) if args.out else None)
    elif args.cmd == "tfidf":
        from labeler.prefilter.text_models import train_tfidf

        train_tfidf(Path(args.out) if args.out else None)
    elif args.cmd == "tabular":
        from labeler.prefilter.tabular import train_tabular

        train_tabular(Path(args.out) if args.out else None)
    elif args.cmd == "ensemble":
        from labeler.prefilter.ensemble import fit_ensemble, set_default

        if args.ens_cmd == "fit":
            fit_ensemble(Path(args.out) if args.out else None)
        else:
            if not (args.variant and args.reason):
                raise SystemExit("set-default needs --variant and --reason")
            set_default(args.variant, args.reason)
    elif args.cmd == "encoder":
        from labeler.prefilter import transformer as T

        if args.enc_cmd == "fetch":
            args.repo = args.repo or T.BASE_REPO
            args.revision = args.revision or T.BASE_REVISION
        if args.enc_cmd == "train":
            args.out = args.out or str(T.WORK_DIR)
        if args.enc_cmd == "export":
            args.work = args.work or str(T.WORK_DIR)
        _encoder(args)
    elif args.cmd == "embeddings":
        from labeler.prefilter import embeddings as EM

        if args.emb_cmd == "embed":
            _, x = EM.embed(args.source, args.split, args.threads)
            print(f"{args.source} {args.split}: {x.shape[0]} vectors of {x.shape[1]} dims")
        elif args.emb_cmd == "fit":
            EM.fit(Path(args.out) if args.out else None)
        else:
            EM.evaluate(args.splits, args.reason, Path(args.out) if args.out else None)
    elif args.cmd == "package":
        from labeler.prefilter.ensemble import package

        package()
    elif args.cmd == "thresholds":
        from labeler.prefilter.ensemble import choose_thresholds

        choose_thresholds(args.recall_target, Path(args.out))
    elif args.cmd == "report":
        from labeler.prefilter.ensemble import report

        report(args.splits.split(","), args.reason, Path(args.out))
    elif args.cmd == "router":
        from labeler.prefilter.ensemble import router_points

        router_points(args.model, [float(x) for x in args.losses.split(",")], args.check_split, args.reason, Path(args.out))
    elif args.cmd == "latency":
        from labeler.prefilter.ensemble import latency_report

        latency_report(args.n, args.encoder, Path(args.out) if args.out else None)
    elif args.cmd == "assess":
        from labeler.data import load_split
        from labeler.policy import load_policy
        from labeler.prefilter.ensemble import load_prefilter
        from labeler.prefilter.features import as_posting

        df = load_split(args.split)
        row = df[df.job_id == args.job_id]
        if row.empty:
            raise SystemExit(f"job_id {args.job_id} not in {args.split}")
        out = load_prefilter().assess(as_posting(row.iloc[0].to_dict()), load_policy(args.policy))
        print(json.dumps({"risk": out.risk, "model_scores": out.model_scores, "latency_ms": out.latency_ms,
                          "signals": [s.to_dict() for s in out.signals]}, indent=2, ensure_ascii=False))
