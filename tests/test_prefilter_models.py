from __future__ import annotations

import json
import time

import numpy as np
import pytest

from labeler import ARTIFACTS_DIR, REPO_ROOT
from labeler.policy import load_policy
from labeler.prefilter import features as F
from labeler.schemas import TEXT_FIELDS, Label, LabelResult

MODELS = REPO_ROOT / "models"
pytestmark = pytest.mark.skipif(not (MODELS / "MANIFEST.json").exists(), reason="models/ not built")


@pytest.fixture(scope="module")
def v1():
    return load_policy("v1")


@pytest.fixture(scope="module")
def postings():
    from labeler.data import load_split

    df = load_split("dev_val")
    return F.postings_of(df.sample(60, random_state=0))


def test_manifest_matches_files_and_budget():
    from labeler.prefilter.ensemble import SIZE_BUDGET_BYTES, sha256_file

    manifest = json.loads((MODELS / "MANIFEST.json").read_text())
    on_disk = {str(p.relative_to(MODELS)) for p in MODELS.rglob("*") if p.is_file() and p.name != "MANIFEST.json"}
    assert on_disk == set(manifest["files"])
    for rel, entry in manifest["files"].items():
        assert sha256_file(MODELS / rel) == entry["sha256"], rel
    assert manifest["total_bytes"] <= SIZE_BUDGET_BYTES


def test_serving_fast_paths_match_reference(postings):
    from labeler.prefilter.tabular import TabularModel
    from labeler.prefilter.text_models import load_tfidf

    tfidf = load_tfidf(MODELS / "tfidf.joblib")
    texts = [F.model_text(p) for p in postings]
    assert np.allclose(tfidf.decision(texts), tfidf.decision_reference(texts), atol=1e-4)
    tab = TabularModel(MODELS)
    probs = tfidf.proba(texts)
    assert np.allclose(tab.raw(postings, probs), tab.raw(postings, probs, use_pandas=True), atol=1e-9)


def test_assess_fast_path_latency_and_output(v1, postings):
    from labeler.prefilter.ensemble import TierZeroPrefilter

    pre = TierZeroPrefilter(encoder="off")
    for p in postings[:5]:
        pre.assess(p, v1)
    times = []
    for p in postings:
        t0 = time.perf_counter()
        out = pre.assess(p, v1)
        times.append((time.perf_counter() - t0) * 1000)
        assert 0.0 <= out.risk <= 1.0 and out.risk == out.model_scores["ensemble"]
        assert {"tfidf", "tabular", "ensemble_fast"} <= set(out.model_scores)
        for s in out.signals:
            if s.kind == "pattern":
                assert p.text_of(s.field)[s.start : s.end] == s.detail
    assert np.percentile(times, 95) < 100.0


@pytest.mark.skipif(not (MODELS / "encoder" / "model.int8.onnx").exists(), reason="encoder not exported")
def test_assess_with_encoder_latency(v1, postings):
    from labeler.prefilter.ensemble import TierZeroPrefilter

    pre = TierZeroPrefilter(encoder="on")
    for p in postings[:3]:
        pre.assess(p, v1)
    times = []
    for p in postings[:30]:
        t0 = time.perf_counter()
        out = pre.assess(p, v1)
        times.append((time.perf_counter() - t0) * 1000)
        assert "transformer" in out.model_scores and "ensemble_full" in out.model_scores
    assert np.percentile(times, 95) < 1000.0


@pytest.mark.skipif(not (MODELS / "encoder" / "model.int8.onnx").exists(), reason="encoder not exported")
def test_batch_scoring_equals_single_posting_assess(v1, postings):
    from labeler.prefilter.ensemble import TierZeroPrefilter

    pre = TierZeroPrefilter(encoder="on")
    batch = pre.score_postings(postings[:12])
    for i, p in enumerate(postings[:12]):
        single = pre.assess(p, v1).model_scores
        for key in ("tfidf", "tabular", "transformer", "ensemble_fast", "ensemble_full"):
            assert single[key] == pytest.approx(float(batch[key].iloc[i]), abs=1e-9), key


@pytest.mark.skipif(not (MODELS / "encoder" / "model.int8.onnx").exists(), reason="encoder not exported")
def test_serving_does_not_import_torch():
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from labeler.data import load_split\n"
        "from labeler.policy import load_policy\n"
        "from labeler.prefilter.ensemble import TierZeroPrefilter\n"
        "from labeler.prefilter.features import postings_of\n"
        "p = postings_of(load_split('dev_val').head(2))[0]\n"
        "TierZeroPrefilter(encoder='on').assess(p, load_policy('v1'))\n"
        "assert 'torch' not in sys.modules and 'transformers' not in sys.modules, 'serving imported torch'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=REPO_ROOT)


@pytest.mark.parametrize("model", ["tfidf", "tabular", "ensemble"])
def test_classifier_engines_return_valid_results(v1, postings, model):
    from labeler.prefilter.engines import build_classifier_engine

    engine = build_classifier_engine(model=model, t_low=0.02, t_high=0.3, encoder="off")
    seen = set()
    for p in postings:
        r = engine.label(p, v1)
        LabelResult.model_validate(r.model_dump())
        seen.add(r.label)
        score = r.risk_score if model == "ensemble" else None
        if score is not None:
            want = Label.VIOLATING if score >= 0.3 else Label.NEEDS_REVIEW if score >= 0.02 else Label.ALLOWED
            assert r.label == want
        assert r.decided_by == model
        texts = [p.text_of(f) for f in TEXT_FIELDS]
        assert all(any(q in t for t in texts) for q in r.evidence)
        if r.label == Label.ALLOWED:
            assert not r.policy_sections and not r.evidence
    assert Label.ALLOWED in seen


def test_classifier_engine_rejects_bad_thresholds():
    from labeler.prefilter.engines import build_classifier_engine

    with pytest.raises(ValueError):
        build_classifier_engine(model="tfidf", t_low=0.5, t_high=0.1, encoder="off")
    with pytest.raises(ValueError):
        build_classifier_engine(model="rules", t_low=0.1, t_high=0.5)


CKPT_DIR = ARTIFACTS_DIR / "models" / "prefilter" / "encoder"


@pytest.mark.skipif(not (MODELS / "encoder" / "meta.json").exists() or not list(CKPT_DIR.glob("epoch_*.pt")),
                    reason="needs the training checkpoint (artifacts/) and the exported encoder")
def test_onnx_int8_matches_torch_on_a_few_items(postings):
    pytest.importorskip("torch")
    from labeler.prefilter.transformer import OnnxEncoder, load_checkpoint, torch_logits

    meta = json.loads((MODELS / "encoder" / "meta.json").read_text())
    model, _, _ = load_checkpoint(CKPT_DIR / meta["checkpoint"])
    enc = OnnxEncoder(MODELS / "encoder", threads=2)
    seqs = [enc.ids(p) for p in postings[:8]]
    t = torch_logits(model, seqs, enc.pad_id)[:, 0]
    q = enc.logits_ids(seqs)[:, 0]
    cal = meta["calibration"]
    pt, pq = F.sigmoid(cal["a"] * t + cal["b"]), F.sigmoid(cal["a"] * q + cal["b"])
    assert np.max(np.abs(pt - pq)) < 0.05
    assert np.corrcoef(t, q)[0, 1] > 0.99


def test_embedding_classifier_is_stored_exactly_and_finetuned_rows_are_held_out():
    import pandas as pd
    from sklearn.linear_model import LogisticRegression

    from labeler.prefilter import embeddings as EM

    rng = np.random.default_rng(0)
    y = (rng.random(600) < 0.15).astype(int)
    x = rng.normal(size=(600, 8)) + y[:, None] * np.linspace(0.2, 1.5, 8)
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    model, prob = EM._fit_lr(x, y, F.cv_folds(y))
    ref = LogisticRegression(C=model["C"], class_weight="balanced", max_iter=5000).fit(x, y)
    a, b = model["platt"]
    np.testing.assert_allclose(EM._lr_prob(model, x), F.sigmoid(a * ref.decision_function(x) + b), rtol=1e-6)
    assert model["C"] in EM.C_GRID and prob.shape == (600,) and 0 < prob.min() and prob.max() < 1
    assert model["oof"]["pr_auc"] > y.mean()
    df = pd.DataFrame({"job_id": [str(i) for i in range(600)], "fraudulent": y})
    rows = EM._rows("finetuned", "dev_train", df)
    assert (F.cv_folds(y)[rows] == F.ENCODER_HOLDOUT_FOLD).all() and 0 < len(rows) < 600
    assert len(EM._rows("base", "dev_train", df)) == 600 and len(EM._rows("finetuned", "dev_val", df)) == 600
