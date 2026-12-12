from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from labeler.policy import FieldHint, Policy
from labeler.prefilter.base import Signal
from labeler.schemas import TEXT_FIELDS, Posting
from labeler.textmatch import compile_hint, hint_subject, map_span

MAX_MATCHES_PER_HINT_FIELD = 5
__all__ = ["CompiledPack", "compile_pack", "map_span", "normalize_with_map", "scan"]


def normalize_with_map(text: str) -> tuple[str, list[int] | None]:
    return hint_subject(text)


def field_hint_fires(posting: Posting, hint: FieldHint) -> tuple[bool, str]:
    value = getattr(posting, hint.field, "")
    if value is None:
        return False, f"{hint.field} is not provided by this source"
    if hint.empty is not None:
        is_empty = not str(value or "").strip()
        return is_empty == hint.empty, f"{hint.field} is {'empty' if hint.empty else 'present'}"
    if hint.equals is not None:
        if isinstance(hint.equals, bool):
            return bool(value) == hint.equals, f"{hint.field} is {str(hint.equals).lower()}"
        return str(value or "").strip().lower() == hint.equals.strip().lower(), f"{hint.field} = {hint.equals!r}"
    return False, ""


@dataclass
class CompiledSection:
    id: str
    patterns: list[Any]
    field_hints: list[FieldHint]


class CompiledPack:
    def __init__(
        self, policy: Policy, fields: tuple[str, ...] = TEXT_FIELDS, compiler: Callable[[str], Any] = compile_hint
    ) -> None:
        self.version = policy.version
        self.content_hash = policy.content_hash()
        self.fields = fields
        self.sections = [
            CompiledSection(s.id, [compiler(h) for h in s.hints], list(s.field_hints)) for s in policy.sections
        ]

    @property
    def section_ids(self) -> list[str]:
        return [s.id for s in self.sections]

    def scan(self, posting: Posting) -> list[Signal]:
        signals: list[Signal] = []
        for field in self.fields:
            text = posting.text_of(field)
            if not text:
                continue
            norm, index = normalize_with_map(text)
            for sec in self.sections:
                for hi, pat in enumerate(sec.patterns):
                    for n, m in enumerate(pat.finditer(norm)):
                        if n >= MAX_MATCHES_PER_HINT_FIELD:
                            break
                        if m.end() == m.start():
                            continue
                        start, end = map_span(index, m.start(), m.end())
                        signals.append(Signal(sec.id, "pattern", field, text[start:end], start, end, hi))
        for sec in self.sections:
            for hi, fh in enumerate(sec.field_hints):
                fires, detail = field_hint_fires(posting, fh)
                if fires:
                    signals.append(Signal(sec.id, "field", fh.field, detail, -1, -1, hi))
        return signals


_CACHE: dict[str, CompiledPack] = {}


def compile_pack(policy: Policy) -> CompiledPack:
    key = f"{policy.version}:{policy.content_hash()}"
    pack = _CACHE.get(key)
    if pack is None:
        pack = _CACHE[key] = CompiledPack(policy)
    return pack


def scan(posting: Posting, policy: Policy) -> list[Signal]:
    return compile_pack(policy).scan(posting)


def build_rules_engine(**kwargs):
    from labeler.prefilter.engines import build_rules_engine as factory

    return factory(**kwargs)


def hints_report(policy_version: str, split: str, n_examples: int, out: Path | None) -> str:
    from labeler.data import load_split
    from labeler.policy import load_policy
    from labeler.prefilter.features import postings_of

    if split != "dev_train":
        raise SystemExit("hint refinement uses dev_train only")
    policy = load_policy(policy_version)
    pack = compile_pack(policy)
    df = load_split(split)
    y = df.fraudulent.to_numpy()
    n_f, n_l = int(y.sum()), int((y == 0).sum())
    prior = n_f / len(y)
    hits: dict[tuple[str, str, int], list[set[int]]] = {}
    examples: dict[tuple[str, str, int], list[Counter]] = {}
    section_hits: dict[str, list[set[int]]] = {sid: [set(), set()] for sid in pack.section_ids}
    for row, (p, label) in enumerate(zip(postings_of(df), y, strict=True)):
        for s in pack.scan(p):
            key = (s.section, s.kind, s.hint_index)
            hits.setdefault(key, [set(), set()])[int(label)].add(row)
            if s.kind == "pattern":
                examples.setdefault(key, [Counter(), Counter()])[int(label)][s.detail.lower()] += 1
            section_hits[s.section][int(label)].add(row)

    def line(name: str, legit: set[int], fraud: set[int]) -> str:
        hf, hl = len(fraud) / n_f, len(legit) / n_l
        prec = len(fraud) / (len(fraud) + len(legit)) if fraud or legit else 0.0
        lift = prec / prior if prec else 0.0
        return f"| {name} | {len(fraud)} ({hf:.1%}) | {len(legit)} ({hl:.1%}) | {prec:.3f} | {lift:.1f} |"

    lines = [
        f"# Hint report: policy {policy.version} ({policy.content_hash()}) on {split}",
        "",
        (f"{len(y)} postings, {n_f} fraudulent, {n_l} legitimate (prevalence {prior:.3f}). Hit = at least one match "
        "in any text field (pattern) or the field condition holds (field). Precision is at the split's prevalence; "
        "lift = precision / prevalence."),
        "",
        "| hint | fraud hit | legit hit | precision | lift |",
        "|---|---|---|---|---|",
    ]
    for sec in policy.sections:
        legit, fraud = section_hits[sec.id]
        lines.append(line(f"**{sec.id} any hint**", legit, fraud))
        for hi, pattern in enumerate(sec.hints):
            legit, fraud = hits.get((sec.id, "pattern", hi), [set(), set()])
            lines.append(line(f"{sec.id} p{hi} `{pattern.replace('|', '¦')}`", legit, fraud))
        for hi, fh in enumerate(sec.field_hints):
            legit, fraud = hits.get((sec.id, "field", hi), [set(), set()])
            lines.append(line(f"{sec.id} f{hi} {fh.model_dump(exclude_none=True)}", legit, fraud))
    lines += ["", "## Most frequent matched strings (lower-cased), fraud / legit", ""]
    for sec in policy.sections:
        for hi, _ in enumerate(sec.hints):
            ex = examples.get((sec.id, "pattern", hi))
            if not ex:
                lines.append(f"- {sec.id} p{hi}: no matches")
                continue
            fr = "; ".join(f"`{t[:70]}` ×{c}" for t, c in ex[1].most_common(n_examples)) or "-"
            lg = "; ".join(f"`{t[:70]}` ×{c}" for t, c in ex[0].most_common(n_examples)) or "-"
            lines.append(f"- {sec.id} p{hi} fraud: {fr}")
            lines.append(f"  - legit: {lg}")
    text = "\n".join(lines) + "\n"
    print(text)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
    return text


def hints_discover(min_fraud_docs: int, top: int, grep: str | None, out: Path | None) -> str:
    import numpy as np
    from sklearn.feature_extraction.text import CountVectorizer

    from labeler.data import load_split
    from labeler.prefilter.features import postings_of

    df = load_split("dev_train")
    y = df.fraudulent.to_numpy()
    docs = [p.full_text() for p in postings_of(df)]
    vec = CountVectorizer(ngram_range=(1, 3), min_df=5, binary=True, token_pattern=r"(?u)\b\w[\w'$#]*\b")
    x = vec.fit_transform(docs)
    terms = np.array(vec.get_feature_names_out())
    f = np.asarray(x[y == 1].sum(0)).ravel()
    lg = np.asarray(x[y == 0].sum(0)).ravel()
    n_f, n_l = int(y.sum()), int((y == 0).sum())
    log_odds = np.log((f + 0.5) / (n_f - f + 0.5)) - np.log((lg + 0.5) / (n_l - lg + 0.5))
    keep = f >= min_fraud_docs
    if grep:
        keep &= np.array([bool(re.search(grep, t)) for t in terms])
    idx = np.flatnonzero(keep)
    idx = idx[np.argsort(-log_odds[idx])][:top]
    lines = [f"# Candidate phrases on dev_train ({n_f} fraud / {n_l} legit), min fraud docs {min_fraud_docs}"
             + (f", grep `{grep}`" if grep else ""), "", "| phrase | fraud docs | legit docs | log-odds |", "|---|---|---|---|"]
    lines += [f"| {terms[i]} | {int(f[i])} | {int(lg[i])} | {log_odds[i]:.2f} |" for i in idx]
    text = "\n".join(lines) + "\n"
    print(text)
    if out:
        out.write_text(text)
    return text
