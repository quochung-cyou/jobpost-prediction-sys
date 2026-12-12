from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any
from unittest import mock

from labeler import REPO_ROOT

OUT_DIR = REPO_ROOT / "experiments" / "15_intake_hardening"
GOLDEN_PATH = REPO_ROOT / "tests" / "golden" / "tier0_dev_val.json"
LENGTH_SPLITS = ("dev_train", "dev_val", "ext_raw", "ext_masked", "ext_text", "ext_logo", "ext_sample")
MATCH_SPLITS = ("dev_val", "dev_train", "ext_raw")
GOLDEN_N = 100


def _write(out: Path | None, name: str, doc: dict, md: list[str]) -> None:
    text = "\n".join(md) + "\n"
    print(text)
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{name}.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
        (out / f"{name}.md").write_text(text)


def _postings(split: str):
    from labeler.data import load_split, to_postings

    return to_postings(load_split(split))


def lengths(out: Path | None) -> dict:
    import numpy as np

    from labeler.data import fixed_eval_ids, load_split
    from labeler.schemas import FIELD_CAPS, JOB_ID_PATTERN, TEXT_FIELDS, Posting
    from labeler.sources import STRING_FIELDS

    str_fields = [f for f in Posting.model_fields if f == "job_id" or f in STRING_FIELDS]
    job_id_re = re.compile(JOB_ID_PATTERN)
    doc: dict[str, Any] = {"fields": {}, "splits": {}, "job_id": {}, "caps": FIELD_CAPS}
    per_field: dict[str, dict[str, dict]] = {f: {} for f in str_fields}
    bad_ids: dict[str, list[str]] = {}
    for split in LENGTH_SPLITS:
        df = load_split(split)
        doc["splits"][split] = {"rows": len(df)}
        for f in str_fields:
            n = df[f].fillna("").astype(str).str.len().to_numpy()
            per_field[f][split] = {
                "max": int(n.max()),
                "p99_9": round(float(np.percentile(n, 99.9)), 1),
                "over_8000": int((n > 8000).sum()),
                "over_cap": int((n > FIELD_CAPS[f]).sum()) if f in FIELD_CAPS else None,
            }
        text_total = sum(df[f].fillna("").astype(str).str.len() for f in TEXT_FIELDS).to_numpy()
        doc["splits"][split]["text_total_max"] = int(text_total.max())
        doc["splits"][split]["text_total_p99_9"] = round(float(np.percentile(text_total, 99.9)), 1)
        ids = df["job_id"].astype(str)
        bad_ids[split] = sorted(i for i in ids if not job_id_re.fullmatch(i))
        longest = np.maximum.reduce([df[f].fillna("").astype(str).str.len().to_numpy() for f in TEXT_FIELDS])
        doc["splits"][split]["postings_over_8000"] = int((longest > 8000).sum())
    fixed = fixed_eval_ids()
    bad_ids["fixed_eval (ids only)"] = sorted(i for i in fixed if not job_id_re.fullmatch(i))
    fe = load_split("fixed_eval")
    fe_longest = np.maximum.reduce([fe[f].fillna("").astype(str).str.len().to_numpy() for f in TEXT_FIELDS])
    doc["fixed_eval_postings_over_8000"] = int((fe_longest > 8000).sum())
    doc["fields"] = per_field
    checked = {**{s: doc["splits"][s]["rows"] for s in LENGTH_SPLITS}, "fixed_eval (ids only)": len(fixed)}
    doc["job_id"] = {"pattern": JOB_ID_PATTERN, "checked": checked, "failing": bad_ids}

    md = [
        "# Field lengths per split, and the intake caps",
        "",
        "Characters (Python `len`). `max` / `p99.9` per split; the cap is enforced at intake "
        "(`labeler.schemas.FIELD_CAPS`). Splits: " + ", ".join(f"{s} ({doc['splits'][s]['rows']})" for s in LENGTH_SPLITS) + ".",
        "",
        "| field | cap | " + " | ".join(f"{s} max / p99.9" for s in LENGTH_SPLITS) + " |",
        "|---|---|" + "---|" * len(LENGTH_SPLITS),
    ]
    for f in str_fields:
        cells = [f"{per_field[f][s]['max']:,} / {per_field[f][s]['p99_9']:,.1f}" for s in LENGTH_SPLITS]
        cap = f"{FIELD_CAPS[f]:,}" if f in FIELD_CAPS else "-"
        md.append(f"| {f} | {cap} | " + " | ".join(cells) + " |")
    md.append(
        "| text fields together | 100,000 (`LABELER_MAX_POSTING_CHARS`) | "
        + " | ".join(f"{doc['splits'][s]['text_total_max']:,} / {doc['splits'][s]['text_total_p99_9']:,.1f}" for s in LENGTH_SPLITS)
        + " |"
    )
    over = {s: sum(per_field[f][s]["over_8000"] for f in TEXT_FIELDS) for s in LENGTH_SPLITS}
    over_cap = {s: sum(per_field[f][s]["over_cap"] or 0 for f in str_fields) for s in LENGTH_SPLITS}
    md += [
        "",
        "Text fields over 8,000 characters, the prompt's former per-field cut (field count): "
        + ", ".join(f"{s} {n}" for s, n in over.items()) + ".",
        "Postings with such a field: "
        + ", ".join(f"{s} {doc['splits'][s]['postings_over_8000']}" for s in LENGTH_SPLITS)
        + f", fixed_eval {doc['fixed_eval_postings_over_8000']} (lengths only).",
        "Fields over their intake cap: " + ", ".join(f"{s} {n}" for s, n in over_cap.items()) + ".",
        "",
        f"`job_id` must match `{JOB_ID_PATTERN}`. Ids checked: "
        + ", ".join(f"{s} {n}" for s, n in checked.items())
        + ". Failing: "
        + (", ".join(f"{s}: {ids[:5]}" for s, ids in bad_ids.items() if ids) or "none")
        + ".",
    ]
    _write(out, "field_lengths", doc, md)
    return doc


def _re_compiler(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def _signal_key(s) -> tuple:
    return (s.section, s.kind, s.field, s.start, s.end, s.hint_index, s.detail)


def _old_hint_sections(policy, sections: set[str], posting) -> set[str]:
    from labeler.app.relabel import _field_hint_hits
    from labeler.schemas import TEXT_FIELDS

    hits = set()
    for sid in sections:
        s = policy.section(sid)
        if any(re.search(p, posting.text_of(f), re.IGNORECASE) for p in s.hints for f in TEXT_FIELDS) or any(
            _field_hint_hits(fh, posting) for fh in s.field_hints
        ):
            hits.add(sid)
    return hits


def hint_engines(out: Path | None) -> dict:
    from labeler.app.relabel import hint_sections
    from labeler.policy import available_versions, load_policy
    from labeler.prefilter.rules import CompiledPack
    from labeler.textmatch import FOLD_ENV, fold_enabled

    if os.environ.get(FOLD_ENV):
        raise SystemExit(f"run with {FOLD_ENV} unset: the comparison is of the default matching copy")
    doc: dict[str, Any] = {"unicode_fold": fold_enabled(), "packs": {}}
    md = [
        "# Hint patterns under RE2 and Python `re`",
        "",
        ("Tier 0 (`prefilter.rules.CompiledPack.scan`): every signal (section, field, span, hint index, "
        "matched text), in order, compiled with `labeler.textmatch.compile_hint` (RE2) vs `re.compile(p, "
        "re.IGNORECASE)` on the same matching copy. Re-label selection (`app.relabel.hint_sections`): the "
        "sections whose hints fire, new (RE2 on the matching copy) vs old (`re.search` on the raw field), "
        "every section of the pack per posting."),
        "",
        ("| pack | split | postings | signals (RE2) | signals (re) | postings with a different signal list "
        "| relabel posting x section checks | relabel differences | seconds |"),
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for version in available_versions():
        policy = load_policy(version)
        rx2, rx1 = CompiledPack(policy), CompiledPack(policy, compiler=_re_compiler)
        sections = set(policy.section_ids)
        doc["packs"][version] = {"content_hash": policy.content_hash(), "patterns": sum(len(s.hints) for s in policy.sections), "splits": {}}
        for split in MATCH_SPLITS:
            t0 = time.perf_counter()
            postings = _postings(split)
            n2 = n1 = 0
            diff_ids: list[str] = []
            relabel_diff: list[dict] = []
            for p in postings:
                a = [_signal_key(s) for s in rx2.scan(p)]
                b = [_signal_key(s) for s in rx1.scan(p)]
                n2, n1 = n2 + len(a), n1 + len(b)
                if a != b:
                    diff_ids.append(p.job_id)
                new, old = hint_sections(policy, sections, p), _old_hint_sections(policy, sections, p)
                if new != old:
                    relabel_diff.append({"job_id": p.job_id, "only_new": sorted(new - old), "only_old": sorted(old - new)})
            secs = round(time.perf_counter() - t0, 1)
            doc["packs"][version]["splits"][split] = {
                "postings": len(postings),
                "signals_re2": n2,
                "signals_re": n1,
                "postings_different": len(diff_ids),
                "different_ids": diff_ids[:50],
                "relabel_checks": len(postings) * len(sections),
                "relabel_different": len(relabel_diff),
                "relabel_examples": relabel_diff[:20],
                "seconds": secs,
            }
            md.append(
                f"| {version} | {split} | {len(postings)} | {n2} | {n1} | {len(diff_ids)} | "
                f"{len(postings) * len(sections)} | {len(relabel_diff)} | {secs} |"
            )
    for version, d in doc["packs"].items():
        for split, r in d["splits"].items():
            for ex in r["relabel_examples"][:5]:
                md.append(f"- relabel difference, {version} {split} {ex['job_id']}: only new {ex['only_new']}, only old {ex['only_old']}")
    doc["redos_probe"] = probe = redos_probe()
    md += [
        "",
        (f"ReDoS probe: hint `{probe['pattern']}` in a policy v1 section, tier-0 scan of a posting whose description "
        f"is {probe['text']}: mean {probe['scan_ms_mean']} ms, max {probe['scan_ms_max']} ms over {probe['repeats']} "
        "scans (Python `re` backtracks exponentially on it and is not run)."),
    ]
    _write(out, "hint_engines", doc, md)
    return doc


def redos_probe(repeats: int = 200) -> dict:
    from labeler.policy import Policy, load_policy
    from labeler.prefilter.rules import CompiledPack
    from labeler.schemas import Posting

    pattern = "(a|aa)+$"
    data = load_policy("v1").model_dump(mode="json")
    data["sections"][0]["hints"] = [pattern]
    pack = CompiledPack(Policy.model_validate(data))
    p = Posting(job_id="redos", description="a" * 40 + "b")
    times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        pack.scan(p)
        times.append((time.perf_counter() - t0) * 1000)
    return {"pattern": pattern, "text": "40 `a` then `b`", "repeats": repeats,
            "scan_ms_mean": round(sum(times) / len(times), 4), "scan_ms_max": round(max(times), 4)}


def _with_fold(on: bool, fn, *args):
    from labeler.textmatch import FOLD_ENV

    before = os.environ.get(FOLD_ENV)
    os.environ[FOLD_ENV] = "on" if on else "off"
    try:
        return fn(*args)
    finally:
        if before is None:
            os.environ.pop(FOLD_ENV, None)
        else:
            os.environ[FOLD_ENV] = before


def fold_report(out: Path | None, n_examples: int = 8) -> dict:
    from labeler.policy import available_versions, load_policy
    from labeler.prefilter.rules import CompiledPack
    from labeler.security.injection import detect

    packs = {v: CompiledPack(load_policy(v)) for v in available_versions()}

    def hints(pack, p):
        return [_signal_key(s) for s in pack.scan(p)]

    def detector(p):
        r = detect(p)
        return r.flags, [(h.rule, h.field, h.start, h.end) for h in r.hits]

    doc: dict[str, Any] = {"splits": {}}
    md = [
        "# Unicode folding (LABELER_UNICODE_FOLD): what changes",
        "",
        ("Off: hints match an NFKC copy of each field, the injection detector the sanitised text (homoglyphs "
        "folded). On: both match an NFKC + case-folded copy. A posting counts as changed when its tier-0 "
        "signal list (any pack) or its detector result (flags or hit spans) differs between off and on."),
        "",
        "| split | postings | hint list changed (" + ", ".join(packs) + ") | detector flags changed "
        "| detector hits changed | any change |",
        "|---|---|---|---|---|---|",
    ]
    for split in MATCH_SPLITS:
        postings = _postings(split)
        hint_changed = {v: [] for v in packs}
        flag_changed, hit_changed, examples = [], [], []
        for p in postings:
            any_change = []
            for v, pack in packs.items():
                a, b = _with_fold(False, hints, pack, p), _with_fold(True, hints, pack, p)
                if a != b:
                    hint_changed[v].append(p.job_id)
                    any_change.append({"pack": v, "only_on": sorted(set(b) - set(a))[:3], "only_off": sorted(set(a) - set(b))[:3]})
            (fa, ha), (fb, hb) = _with_fold(False, detector, p), _with_fold(True, detector, p)
            if fa != fb:
                flag_changed.append(p.job_id)
            if ha != hb:
                hit_changed.append(p.job_id)
                any_change.append({"detector": True, "flags_off": fa, "flags_on": fb})
            if any_change and len(examples) < n_examples:
                examples.append({"job_id": p.job_id, "changes": any_change})
        changed = set(flag_changed) | set(hit_changed) | {i for ids in hint_changed.values() for i in ids}
        doc["splits"][split] = {
            "postings": len(postings),
            "hint_changed": {v: len(ids) for v, ids in hint_changed.items()},
            "hint_changed_ids": {v: ids[:50] for v, ids in hint_changed.items()},
            "detector_flags_changed": len(flag_changed),
            "detector_hits_changed": len(hit_changed),
            "detector_changed_ids": sorted(set(flag_changed) | set(hit_changed))[:50],
            "any_changed": len(changed),
            "examples": examples,
        }
        md.append(
            f"| {split} | {len(postings)} | "
            + ", ".join(str(len(ids)) for ids in hint_changed.values())
            + f" | {len(flag_changed)} | {len(hit_changed)} | {len(changed)} |"
        )
    md += ["", "## Examples", ""]
    for split, r in doc["splits"].items():
        for ex in r["examples"]:
            md.append(f"- {split} {ex['job_id']}: {json.dumps(ex['changes'], ensure_ascii=False)[:400]}")
    if not any(r["examples"] for r in doc["splits"].values()):
        md.append("none: no posting of these splits changes")
    _write(out, "fold_report", doc, md)
    return doc


class _Capture:
    def __init__(self) -> None:
        self.body: dict | None = None

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = ""):
        from labeler.llm.client import LLMUnavailable

        self.body = body
        raise LLMUnavailable("captured, not sent")

    def available(self, model_key: str) -> bool:
        return True


class _Recorder:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.rows: list[tuple[str, str, int, int]] = []
        self.misses = 0

    def create(self, model_key: str, body: dict, timeout_s: float = 30.0, tag: str = ""):
        from labeler.agent.budget import estimate_tokens
        from labeler.llm.client import ReplayMiss

        try:
            resp = self.inner.create(model_key, body, timeout_s=timeout_s, tag=tag)
        except ReplayMiss:
            self.misses += 1
            raise
        u = resp.usage
        self.rows.append((tag, model_key, estimate_tokens(body), u.input_tokens + u.cache_read_tokens + u.cache_write_tokens))
        return resp

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


def worst_case_posting():
    from labeler.schemas import FIELD_CAPS, TEXT_FIELDS, Posting

    ch, total = "\U0001f600", 100_000
    data: dict[str, Any] = {"job_id": "worst-case", "title": ch * FIELD_CAPS["title"]}
    rest = [f for f in TEXT_FIELDS if f != "title"]
    for f in rest:
        data[f] = ch * min(FIELD_CAPS[f], (total - FIELD_CAPS["title"]) // len(rest))
    for f, cap in FIELD_CAPS.items():
        if f not in TEXT_FIELDS:
            data[f] = ch * cap
    return Posting(**data)


def tokens(out: Path | None, split: str = "dev_val") -> dict:
    from labeler.agent.budget import estimate_tokens, input_budget
    from labeler.agent.runtime import Clock
    from labeler.agent.tier1 import LabelingAgent
    from labeler.agent.tier2 import EscalationAgent
    from labeler.llm.client import LLMClient, LLMUnavailable
    from labeler.llm.config import role
    from labeler.pipeline import build_cascade, build_single
    from labeler.policy import load_policy
    from labeler.security.injection import detect

    if split == "fixed_eval":
        raise SystemExit("not on fixed_eval")
    policy = load_policy("v1")
    worst = worst_case_posting()
    sizes: dict[str, dict] = {}
    for name, agent, kwargs in (
        ("tier1", LabelingAgent(role("tier1"), _Capture()), {}),
        ("single", LabelingAgent(role("single"), _Capture()), {}),
        ("tier2", EscalationAgent(role("tier2"), _Capture(), use_precedents=True), {"reasons": ["truncated"]}),
    ):
        try:
            with mock.patch("labeler.agent.runtime.over_budget", return_value=None):
                agent.run(worst, policy, Clock(1e9), None, detect(worst), **kwargs)
        except LLMUnavailable:
            pass
        body = agent.client.body
        sizes[name] = {"estimate": estimate_tokens(body), "budget": input_budget(agent.cfg)}
    rec = _Recorder(LLMClient(mode="replay", spend_log=None))
    postings = _postings(split)
    engines = {
        "cascade-prec": build_cascade(prefilter="ensemble-fast", use_precedents=True, client=rec),
        "single-haiku-low": build_single(prefilter="none", model="claude-haiku-5-5", effort="low", client=rec),
    }
    for engine in engines.values():
        for p in postings:
            engine.label(p, policy)
    rows = rec.rows
    ratios = [e / a for _, _, e, a in rows if a]
    by_tag: dict[str, list[float]] = {}
    for tag, _, e, a in rows:
        if a:
            by_tag.setdefault(tag, []).append(e / a)
    biggest = max(rows, key=lambda r: r[2]) if rows else None
    doc = {
        "worst_case_at_caps": sizes,
        "split": split,
        "engines": list(engines),
        "calls": len(rows),
        "replay_misses": rec.misses,
        "estimate_below_recorded": sum(1 for _, _, e, a in rows if e < a),
        "ratio_min": round(min(ratios), 3),
        "ratio_median": round(sorted(ratios)[len(ratios) // 2], 3),
        "ratio_max": round(max(ratios), 3),
        "largest_estimate": {"tag": biggest[0], "estimate": biggest[2], "recorded": biggest[3]} if biggest else None,
        "by_tag": {t: {"calls": len(r), "min": round(min(r), 3), "max": round(max(r), 3)} for t, r in sorted(by_tag.items())},
    }
    md = [
        "# Request-size estimate and budgets",
        "",
        ("Estimate: UTF-8 bytes of the request's system blocks, messages, tools, output schema and tool choice "
        "as canonical JSON (`labeler.agent.budget.estimate_tokens`). A token covers at least one byte, so the "
        "estimate is an upper bound on input tokens."),
        "",
        "## Largest intake-valid posting",
        "",
        ("Text fields at their caps within the 100,000-character total, metadata fields at their caps, every "
        "character 4 bytes in UTF-8 (`worst_case_posting`); first request of each role, policy v1, tier 2 "
        "with precedents and every field whole."),
        "",
        "| role | estimate | budget (config/models.yaml, capped by context - max_tokens) |",
        "|---|---|---|",
        *[f"| {n} | {s['estimate']:,} | {s['budget']:,} |" for n, s in sizes.items()],
        "",
        f"## Estimate vs recorded input tokens ({split}, replayed)",
        "",
        (f"Engines {', '.join(engines)}; {len(postings)} postings each; calls missing from the recording: "
        f"{rec.misses}. Calls: {len(rows)}; estimate below the recorded input "
        f"tokens (input + cache read + cache write): {doc['estimate_below_recorded']}. Estimate / recorded: min "
        f"{doc['ratio_min']}, median {doc['ratio_median']}, max {doc['ratio_max']}."),
        "",
        "| call | calls | min ratio | max ratio |",
        "|---|---|---|---|",
        *[f"| {t} | {r['calls']} | {r['min']} | {r['max']} |" for t, r in doc["by_tag"].items()],
    ]
    _write(out, "token_estimate", doc, md)
    return doc


def golden_items(postings) -> list[dict]:
    from labeler.pipeline import load_prefilter
    from labeler.policy import load_policy
    from labeler.security.injection import detect

    pf, _desc = load_prefilter("ensemble-fast")
    policy = load_policy("v1")
    items = []
    for p in postings:
        out = pf.assess(p, policy)
        items.append(
            {
                "job_id": p.job_id,
                "risk": float(out.risk),
                "hints": [f"{s.section}:{s.kind}:{s.field}:{s.hint_index}:{s.start}-{s.end}" for s in out.signals],
                "detector_flags": detect(p).flags,
            }
        )
    return items


def golden_postings():
    return _postings("dev_val")[:GOLDEN_N]


GOLDEN_LIBRARIES = ("anthropic", "google-re2", "lightgbm", "numpy", "onnxruntime", "scikit-learn", "scipy")


def sdk_retry_schedule() -> dict[str, float]:
    from anthropic import _constants

    return {"initial_retry_delay": _constants.INITIAL_RETRY_DELAY, "max_retry_delay": _constants.MAX_RETRY_DELAY}


def golden(path: Path) -> dict:
    from importlib import metadata

    from labeler.pipeline import load_prefilter

    _, desc = load_prefilter("ensemble-fast")
    versions = {}
    for name in GOLDEN_LIBRARIES:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    doc = {
        "about": ("Served tier-0 outputs (ensemble-fast risk, policy v1 hint signals, detector flags) for the first "
        f"{GOLDEN_N} dev_val postings, and the SDK retry backoff; tests/test_golden.py compares (risk to 1e-6). "
        "Rewrite with `labeler intake golden` only for an intended model or rule change."),
        "prefilter": desc,
        "libraries_when_written": versions,
        "sdk_retry": sdk_retry_schedule(),
        "items": golden_items(golden_postings()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    counts = Counter(bool(i["hints"]) for i in doc["items"])
    print(f"wrote {path}: {len(doc['items'])} postings, {counts[True]} with hints, "
          f"{sum(bool(i['detector_flags']) for i in doc['items'])} flagged")
    return doc


EQUIVALENCE_RUNS = tuple(
    (split, run) for split in ("dev_val", "ext_sample") for run in ("cascade-prec", "cascade-noprec", "cascade-gated-noprec", "single-haiku-low")
)
COMPARED = ("label", "policy_sections", "decided_by")


FORMER_CUT = 8000


def _long_fields(posting) -> list[str]:
    from labeler.schemas import TEXT_FIELDS
    from labeler.security.injection import sanitized_posting

    clean = sanitized_posting(posting)
    return [f for f in TEXT_FIELDS if len(clean.text_of(f)) > FORMER_CUT]


def _is_miss(error: str) -> bool:
    return "no cached response" in error or "ReplayMiss" in error


def compare(prefix: str, out: Path | None, only: list[str] | None = None) -> dict:
    from labeler.evaluate import RUNS_DIR, read_predictions

    doc: dict[str, Any] = {"prefix": prefix, "runs": []}
    md = [
        "# Replay equivalence",
        "",
        f"Committed runs vs the same engine re-run in replay mode (`{prefix}<run>`), compared per item on "
        + ", ".join(COMPARED) + ". Designed change: a posting with a text field over 8,000 characters (the "
        "former prompt cut; such fields are now read whole).",
        "",
        "| split | run | items compared | changed | changed, field over 8,000 | changed, other | missing | replay misses (items) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    changes_md: list[str] = []
    for split, run in (r for r in EQUIVALENCE_RUNS if not only or f"{r[0]}/{r[1]}" in only):
        base_dir, new_dir = REPO_ROOT / "runs" / split / run, RUNS_DIR / split / f"{prefix}{run}"
        base = {r["job_id"]: r for r in read_predictions(base_dir)}
        new = {r["job_id"]: r for r in read_predictions(new_dir)}
        postings = {p.job_id: p for p in _postings(split)}
        missing = sorted(set(base) - set(new))
        misses = sorted(j for j, r in new.items() if any(_is_miss(e) for e in r.get("errors") or []))
        changed, designed, other = [], [], []
        for job_id in sorted(set(base) & set(new)):
            a, b = base[job_id], new[job_id]
            diff = {k: (a.get(k), b.get(k)) for k in COMPARED if a.get(k) != b.get(k)}
            if not diff:
                continue
            cut = _long_fields(postings[job_id])
            item = {
                "job_id": job_id,
                "diff": diff,
                "long_fields": cut,
                "escalate": next((s for s in b.get("route", []) if s.startswith("escalate:")), None),
                "replay_miss": job_id in misses,
                "errors": [e[:160] for e in b.get("errors") or []],
            }
            changed.append(item)
            (designed if cut else other).append(item)
        undesigned_misses = [j for j in misses if not _long_fields(postings[j])]
        row = {
            "split": split, "run": run, "compared": len(set(base) & set(new)), "changed": len(changed),
            "changed_truncated": len(designed), "changed_other": len(other), "missing": missing,
            "replay_miss_items": misses, "replay_miss_items_not_truncated": undesigned_misses, "changes": changed,
        }
        doc["runs"].append(row)
        md.append(
            f"| {split} | {run} | {row['compared']} | {len(changed)} | {len(designed)} | {len(other)} | {len(missing)} | "
            f"{len(misses)} ({len(undesigned_misses)} without a field over 8,000) |"
        )
        for item in changed:
            what = "; ".join(f"{k} {v[0]} -> {v[1]}" for k, v in item["diff"].items())
            why = (f"over 8,000 characters: {', '.join(item['long_fields'])}" if item["long_fields"] else "NOT EXPLAINED")
            changes_md.append(
                f"- {split} {run} {item['job_id']}: {what}; {why}; {item['escalate'] or 'no escalation'}"
                + ("; tier-2 request not recorded (replay miss)" if item["replay_miss"] else "")
            )
    md += ["", "## Changed items", "", *(changes_md or ["none"])]
    _write(out, "equivalence", doc, md)
    return doc


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="labeler intake")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("lengths", "hint-engines", "fold-report", "tokens", "compare"):
        s = sub.add_parser(name)
        s.add_argument("--out", type=Path, default=OUT_DIR)
        if name == "compare":
            s.add_argument("--prefix", default="replay-check-intake-")
            s.add_argument("--only", action="append", default=[], help="compare only these runs, as split/run")
    g = sub.add_parser("golden")
    g.add_argument("--path", type=Path, default=GOLDEN_PATH)
    args = ap.parse_args(argv)
    if args.cmd == "lengths":
        lengths(args.out)
    elif args.cmd == "hint-engines":
        hint_engines(args.out)
    elif args.cmd == "fold-report":
        fold_report(args.out)
    elif args.cmd == "tokens":
        tokens(args.out)
    elif args.cmd == "compare":
        compare(args.prefix, args.out, args.only)
    else:
        golden(args.path)


if __name__ == "__main__":
    main()
