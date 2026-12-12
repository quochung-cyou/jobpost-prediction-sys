from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np
import pandas as pd

from labeler.schemas import TEXT_FIELDS, Posting

SEED = 20261209
N_FOLDS = 5
ENCODER_HOLDOUT_FOLD = 4

PLACEHOLDER_RE = re.compile(r"#(EMAIL|PHONE|URL)_[0-9a-f]+#")
MONEY_RE = re.compile(r"[$£€]\s?\d[\d,.]*\s*[kK]?")
CATEGORICALS: tuple[str, ...] = (
    "employment_type",
    "required_experience",
    "required_education",
    "industry",
    "function",
    "country",
)
BOOLEANS: tuple[str, ...] = ("telecommuting", "has_company_logo", "has_questions")


def as_posting(row: Posting | dict[str, Any]) -> Posting:
    if isinstance(row, Posting):
        return row
    from labeler.sources import posting_from_row

    return posting_from_row(row)


def postings_of(df: pd.DataFrame) -> list[Posting]:
    return [as_posting(r) for r in df.to_dict("records")]


def labels_of(df: pd.DataFrame) -> np.ndarray:
    return df["fraudulent"].to_numpy(dtype=int)


def cv_folds(y: np.ndarray, n_folds: int = N_FOLDS, seed: int = SEED) -> np.ndarray:
    from sklearn.model_selection import StratifiedKFold

    folds = np.full(len(y), -1, dtype=int)
    for k, (_, val) in enumerate(StratifiedKFold(n_folds, shuffle=True, random_state=seed).split(np.zeros(len(y)), y)):
        folds[val] = k
    return folds


def model_text(p: Posting) -> str:
    parts = []
    for f in TEXT_FIELDS:
        if getattr(p, f) is None:
            continue
        value = PLACEHOLDER_RE.sub(lambda m: f" {m.group(1).lower()}placeholder ", p.text_of(f)).strip()
        parts.append(f"[{f}] {value if value else '(empty)'}")
    return "\n".join(parts)


ENCODER_FIELDS: tuple[str, ...] = ("title", "company_profile", "description", "requirements")
ENCODER_BUDGETS: dict[str, int] = {"title": 24, "company_profile": 64, "description": 160, "requirements": 48}
ENCODER_SPILL_ORDER: tuple[str, ...] = ("description", "requirements", "company_profile", "title")


def encoder_field_texts(p: Posting) -> list[tuple[str, str]]:
    return [(f, p.text_of(f).strip() or "(empty)") for f in ENCODER_FIELDS if getattr(p, f) is not None]


def allocate_budget(lengths: dict[str, int], budgets: dict[str, int], total: int) -> dict[str, int]:
    scale = total / max(1, sum(budgets.values()))
    alloc = {f: min(lengths[f], int(budgets[f] * scale)) for f in lengths}
    spare = total - sum(alloc.values())
    for f in ENCODER_SPILL_ORDER:
        if spare <= 0:
            break
        if f in lengths:
            extra = min(spare, lengths[f] - alloc[f])
            alloc[f] += extra
            spare -= extra
    return alloc


def encoder_ids(p: Posting, tokenizer: Any, max_len: int) -> list[int]:
    cls_id, sep_id = tokenizer.token_to_id("[CLS]"), tokenizer.token_to_id("[SEP]")
    names = {"title": "title", "company_profile": "company", "description": "description", "requirements": "requirements"}
    encoded = {f: tokenizer.encode(f"{names[f]}: {text}", add_special_tokens=False).ids for f, text in encoder_field_texts(p)}
    budget = max_len - 1 - len(encoded)
    alloc = allocate_budget({f: len(v) for f, v in encoded.items()}, ENCODER_BUDGETS, budget)
    ids = [cls_id]
    for f in ENCODER_FIELDS:
        if f in encoded:
            ids += encoded[f][: alloc[f]] + [sep_id]
    return ids


SALARY_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


def parse_salary(text: str) -> dict[str, float]:
    text = (text or "").strip()
    out = {"salary_present": float(bool(text)), "salary_malformed": 0.0, "salary_min_log": math.nan,
           "salary_max_log": math.nan, "salary_span_ratio": math.nan}
    if not text:
        return out
    m = SALARY_RE.match(text)
    if not m:
        out["salary_malformed"] = 1.0
        return out
    lo = float(m.group(1))
    hi = float(m.group(2)) if m.group(2) else lo
    lo, hi = min(lo, hi), max(lo, hi)
    out["salary_min_log"] = math.log10(lo + 1)
    out["salary_max_log"] = math.log10(hi + 1)
    out["salary_span_ratio"] = hi / lo if lo > 0 else math.nan
    return out


def split_location(location: str) -> tuple[str, str, str]:
    parts = [x.strip() for x in (location or "").split(",")]
    parts += [""] * (3 - len(parts))
    return parts[0], parts[1], ", ".join(parts[2:]).strip(", ")


def _ratio(num: float, den: float) -> float:
    return num / den if den else 0.0


def text_stats(text: str, prefix: str) -> dict[str, float]:
    letters = sum(c.isalpha() for c in text)
    upper = sum(c.isupper() for c in text)
    words = text.split()
    return {
        f"{prefix}_len": float(len(text)),
        f"{prefix}_words": float(len(words)),
        f"{prefix}_caps_ratio": _ratio(upper, letters),
        f"{prefix}_excl_per_1k": 1000 * _ratio(text.count("!"), len(text)),
    }


PLACEHOLDER_KINDS: tuple[str, ...] = ("EMAIL", "PHONE", "URL")


def field_parts(text: str) -> tuple[int, ...]:
    return (len(text), len(text.split()), sum(c.isalpha() for c in text), sum(c.isupper() for c in text), text.count("!"),
            text.count("\n"), *(len(re.findall(rf"#{k}_[0-9a-f]+#", text)) for k in PLACEHOLDER_KINDS),
            len(MONEY_RE.findall(text)))


def text_parts(p: Posting) -> dict[str, tuple[int, ...]]:
    return {f: field_parts(p.text_of(f)) for f in TEXT_FIELDS}


def _whole_text_from_parts(parts: dict[str, tuple[int, ...]]) -> dict[str, float]:
    tot = [sum(col) for col in zip(*(parts[f] for f in TEXT_FIELDS), strict=True)]
    chars, words, letters, upper, excl, lines = tot[:6]
    n = chars + len(TEXT_FIELDS) - 1
    out = {"all_len": float(n), "all_words": float(words), "all_caps_ratio": _ratio(upper, letters),
           "all_excl_per_1k": 1000 * _ratio(excl, n)}
    for k, v in zip(PLACEHOLDER_KINDS, tot[6:9], strict=True):
        out[f"n_{k.lower()}_placeholder"] = float(v)
    out["n_money_mentions"] = float(tot[9])
    out["n_lines"] = float(lines + len(TEXT_FIELDS) - 1)
    return out


def engineered(p: Posting, parts: dict[str, tuple[int, ...]] | None = None) -> dict[str, float]:
    feats: dict[str, float] = {}
    for f in TEXT_FIELDS:
        text = p.text_of(f)
        feats[f"{f}_empty"] = float(not text.strip())
        feats[f"{f}_len_log"] = math.log10(len(text) + 1)
    for f in ("location", "department", "salary_range", *CATEGORICALS[:-1]):
        feats[f"{f}_empty"] = float(not p.text_of(f).strip())
    title, profile, description = p.text_of("title"), p.text_of("company_profile"), p.text_of("description")
    if parts is None:
        full = "\n".join(p.text_of(f) for f in TEXT_FIELDS)
        feats.update(text_stats(full, "all"))
    else:
        whole = _whole_text_from_parts(parts)
        feats.update({k: whole[k] for k in ("all_len", "all_words", "all_caps_ratio", "all_excl_per_1k")})
    feats.update({k: v for k, v in text_stats(title, "title").items() if k != "title_len"})
    if parts is None:
        for kind in PLACEHOLDER_KINDS:
            feats[f"n_{kind.lower()}_placeholder"] = float(len(re.findall(rf"#{kind}_[0-9a-f]+#", full)))
        feats["n_money_mentions"] = float(len(MONEY_RE.findall(full)))
        feats["n_lines"] = float(full.count("\n"))
    else:
        feats.update({k: whole[k] for k in ("n_email_placeholder", "n_phone_placeholder", "n_url_placeholder",
                                            "n_money_mentions", "n_lines")})
    feats["title_has_digit"] = float(any(c.isdigit() for c in title))
    feats["company_profile_in_description"] = float(bool(profile.strip()) and profile.strip()[:60] in description)
    feats.update(parse_salary(p.text_of("salary_range")))
    country, region, city = split_location(p.text_of("location"))
    feats["location_parts"] = float(sum(bool(x) for x in (country, region, city)))
    feats["region_empty"] = float(not region)
    feats["city_empty"] = float(not city)
    for b in BOOLEANS:
        feats[b] = float(bool(getattr(p, b)))
    return feats


def categoricals(p: Posting) -> dict[str, str]:
    out = {c: p.text_of(c).strip() for c in CATEGORICALS if c != "country"}
    out["country"] = split_location(p.location)[0]
    return out


SALARY_KEYS: tuple[str, ...] = ("salary_present", "salary_malformed", "salary_min_log", "salary_max_log", "salary_span_ratio")
WHOLE_TEXT_KEYS: tuple[str, ...] = ("all_len", "all_words", "all_caps_ratio", "all_excl_per_1k",
                                    *(f"n_{k.lower()}_placeholder" for k in PLACEHOLDER_KINDS), "n_money_mentions", "n_lines")


def _feature_fields() -> dict[str, tuple[str, ...]]:
    ff: dict[str, tuple[str, ...]] = {}
    for f in TEXT_FIELDS:
        ff[f"{f}_empty"] = ff[f"{f}_len_log"] = (f,)
    for f in ("location", "department", "salary_range", *CATEGORICALS[:-1]):
        ff[f"{f}_empty"] = (f,)
    ff.update(dict.fromkeys(WHOLE_TEXT_KEYS, TEXT_FIELDS))
    ff.update(dict.fromkeys(("title_words", "title_caps_ratio", "title_excl_per_1k", "title_has_digit"), ("title",)))
    ff["company_profile_in_description"] = ("company_profile", "description")
    ff.update(dict.fromkeys(SALARY_KEYS, ("salary_range",)))
    ff.update(dict.fromkeys(("location_parts", "region_empty", "city_empty"), ("location",)))
    ff.update({b: (b,) for b in BOOLEANS})
    ff.update({c: (c,) for c in CATEGORICALS if c != "country"})
    ff["country"] = ("location",)
    return ff


FEATURE_FIELDS: dict[str, tuple[str, ...]] = _feature_fields()


def whole_text_columns(tot: np.ndarray) -> dict[str, np.ndarray]:
    tot = np.asarray(tot, dtype=np.int64)
    chars, words, letters, upper, excl, lines = (tot[:, i] for i in range(6))
    n = chars + len(TEXT_FIELDS) - 1
    out = {"all_len": n.astype(float), "all_words": words.astype(float),
           "all_caps_ratio": np.where(letters != 0, upper / np.where(letters != 0, letters, 1), 0.0),
           "all_excl_per_1k": 1000 * np.where(n != 0, excl / np.where(n != 0, n, 1), 0.0)}
    for i, k in enumerate(PLACEHOLDER_KINDS):
        out[f"n_{k.lower()}_placeholder"] = tot[:, 6 + i].astype(float)
    out["n_money_mentions"] = tot[:, 9].astype(float)
    out["n_lines"] = (lines + len(TEXT_FIELDS) - 1).astype(float)
    return out


def rule_features(signals: Iterable[Any], section_ids: Sequence[str]) -> dict[str, float]:
    counts = {sid: 0 for sid in section_ids}
    hints: dict[str, set[int]] = {sid: set() for sid in section_ids}
    for s in signals:
        if s.kind == "pattern" and s.section in counts:
            counts[s.section] += 1
            hints[s.section].add(s.hint_index)
    feats = {}
    for sid in section_ids:
        key = sid.replace("§", "s")
        feats[f"rule_{key}_hits"] = float(counts[sid])
        feats[f"rule_{key}_distinct"] = float(len(hints[sid]))
    feats["rule_sections_hit"] = float(sum(1 for sid in section_ids if counts[sid]))
    return feats


def logit(p: np.ndarray | float, eps: float = 1e-6) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=float), eps, 1 - eps)
    return np.log(p / (1 - p))


def sigmoid(z: np.ndarray | float) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.asarray(z, dtype=float)))


def prior_shift(p: np.ndarray | float, from_prior: float, to_prior: float) -> np.ndarray:
    return sigmoid(logit(p) + math.log(to_prior / (1 - to_prior)) - math.log(from_prior / (1 - from_prior)))
