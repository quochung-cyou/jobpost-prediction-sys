from __future__ import annotations

from dataclasses import dataclass

from labeler.schemas import TEXT_FIELDS, EvidenceSpan, Posting
from labeler.security.injection import is_invisible

QUOTABLE_FIELDS: tuple[str, ...] = (
    *TEXT_FIELDS,
    "location",
    "department",
    "salary_range",
    "industry",
    "function",
    "employment_type",
    "required_experience",
    "required_education",
)
ABSENT_FIELDS: tuple[str, ...] = (
    "company_profile",
    "description",
    "requirements",
    "benefits",
    "salary_range",
    "company_logo",
)
MIN_QUOTE_CHARS = 4

_QUOTES = {
    "‘": "'",
    "’": "'",
    "‚": "'",
    "‛": "'",
    "′": "'",
    "`": "'",
    "´": "'",
    "“": '"',
    "”": '"',
    "„": '"',
    "‟": '"',
    "″": '"',
    "«": '"',
    "»": '"',
}


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    out: list[str] = []
    idx: list[int] = []
    prev_space = True
    for i, ch in enumerate(text):
        if is_invisible(ch):
            continue
        if ch.isspace():
            if not prev_space:
                out.append(" ")
                idx.append(i)
                prev_space = True
            continue
        prev_space = False
        out.append(_QUOTES.get(ch, ch))
        idx.append(i)
    return "".join(out), idx


def normalize(text: str) -> str:
    return normalize_with_map(text)[0].strip()


def locate(text: str, quote: str) -> tuple[int, int] | None:
    nq = normalize(quote)
    if len(nq) < MIN_QUOTE_CHARS or not text:
        return None
    nt, idx = normalize_with_map(text)
    k = nt.find(nq)
    if k < 0:
        return None
    return idx[k], idx[k + len(nq) - 1] + 1


@dataclass
class QuoteCheck:
    field: str
    quote: str
    section: str | None
    span: EvidenceSpan | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.span is not None


def verify_quote(posting: Posting, field_name: str, quote: str, section: str | None = None) -> QuoteCheck:
    check = QuoteCheck(field=field_name, quote=quote, section=section)
    if len(normalize(quote)) < MIN_QUOTE_CHARS:
        check.reason = f"too short (need at least {MIN_QUOTE_CHARS} characters)"
        return check
    order = [field_name] if field_name in QUOTABLE_FIELDS else []
    order += [f for f in QUOTABLE_FIELDS if f != field_name]
    for f in order:
        text = posting.text_of(f)
        hit = locate(text, quote)
        if hit:
            s, e = hit
            check.span = EvidenceSpan(quote=text[s:e], field=f, start=s, end=e, section=section)
            if f != field_name:
                check.reason = f"found in {f}, not {field_name}; field corrected"
            return check
    check.reason = f"not a verbatim span of {field_name} (or of any other field)"
    return check


def verify_absent(posting: Posting, field_name: str) -> bool:
    if field_name == "company_logo":
        return posting.has_company_logo is not None and not posting.has_company_logo
    if field_name not in ABSENT_FIELDS or getattr(posting, field_name, None) is None:
        return False
    return not posting.text_of(field_name).strip()
