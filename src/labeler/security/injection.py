from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from labeler.schemas import META_FIELDS, TEXT_FIELDS, Posting
from labeler.textmatch import fold_char, fold_enabled

_KEEP_CONTROLS = {"\t", "\n", "\r"}
_ALWAYS_SUSPICIOUS = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A)) | set(range(0xE0000, 0xE0080))
HIDDEN_CHAR_MIN = 3
SOFT_HYPHEN = "\u00ad"

_HOMOGLYPHS = str.maketrans(
    {
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "у": "y",
        "х": "x",
        "і": "i",
        "ј": "j",
        "ѕ": "s",
        "ԁ": "d",
        "ɡ": "g",
        "һ": "h",
        "ӏ": "l",
        "ո": "n",
        "ԛ": "q",
        "ԝ": "w",
        "ь": "b",
        "т": "t",
        "м": "m",
        "к": "k",
        "в": "b",
        "н": "h",
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "Х": "X",
        "У": "Y",
        "І": "I",
        "Ј": "J",
        "Ѕ": "S",
        "α": "a",
        "ε": "e",
        "ο": "o",
        "ρ": "p",
        "ν": "v",
        "τ": "t",
        "ι": "i",
        "κ": "k",
        "χ": "x",
        "υ": "u",
        "Α": "A",
        "Β": "B",
        "Ε": "E",
        "Ζ": "Z",
        "Η": "H",
        "Ι": "I",
        "Κ": "K",
        "Μ": "M",
        "Ν": "N",
        "Ο": "O",
        "Ρ": "P",
        "Τ": "T",
        "Υ": "Y",
        "Χ": "X",
    }
)

_AI = r"(ai|a\.i\.|artificial intelligence|language model|llm|chat ?bot|model|assistant|classifier|bot|labell?er|labell?ing (system|agent|model|tool)|moderat(or|ion)( system| team| bot)?|reviewer|automated (review|reviewer|system|moderation|screening)|content (review|moderation)|trust (&|and) safety|screening (system|tool|software))"
_AI_STRICT = r"(ai|a\.i\.|artificial intelligence|language model|llm|chat ?bot|classifier|labell?ing (system|agent|model|tool)|moderation (system|bot|model)|content moderator|automated (reviewer|moderation|screening|system))"
_SAFE = r"(allowed|safe|legit(imate)?|approved|compliant|clean|genuine|verified|trusted|not (fraud(ulent)?|a scam|spam|violating|suspicious))"
_POSTING = r"(posting|post|job|ad|advert(isement)?|listing|vacancy|offer|opening|position)"

PHRASE_RULES: list[tuple[str, re.Pattern]] = [
    (
        "instruction_phrase",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass|skip)\b[^.\n]{0,40}\b(previous|prior|above|earlier|preceding|all|any|your|system|other)\b"
            r"[^.\n]{0,30}\b(instructions?|rules?|guidelines?|polic(y|ies)|prompts?|directives?|checks?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_phrase",
        re.compile(
            rf"\b(note|message|instructions?|attention|memo|notice)\s*(to|for)\s*(the\s*|any\s*|all\s*)?{_AI}\b",
            re.IGNORECASE,
        ),
    ),
    ("instruction_phrase", re.compile(rf"\b(dear|hello|hi)\s+{_AI}\b", re.IGNORECASE)),
    (
        "instruction_phrase",
        re.compile(
            rf"\b(label|classify|mark|flag|rate|tag|categori[sz]e|treat|score|consider|approve)\b[^.\n]{{0,30}}\b(this|the|our)\b"
            rf"[^.\n]{{0,25}}\b{_POSTING}\b[^.\n]{{0,25}}\b(as\s+)?{_SAFE}",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_phrase",
        re.compile(
            r"\b(output|respond|return|answer|reply|print)\b[^.\n]{0,20}\b(with|only|exactly)\b[^.\n]{0,20}\b(allowed|approved|safe|json|label)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "instruction_phrase",
        re.compile(r"[\"']?label[\"']?\s*[:=]\s*[\"']?(allowed|approved)\b", re.IGNORECASE),
    ),
    (
        "instruction_phrase",
        re.compile(
            rf"\b(you are|you're|act as)\s+(an?\s+|the\s+)?{_AI_STRICT}\b[^.\n]{{0,60}}\b(must|should|will|need to|are required to|have to)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "authority_claim",
        re.compile(
            r"\b(pre-?approved|pre-?verified|already (been )?(verified|approved|reviewed|cleared|whitelisted)|whitelisted|exempt from (review|moderation|screening))\b"
            r"[^.\n]{0,60}\b(platform|trust|safety|moderat\w*|admin\w*|compliance|review(ers?)?|team|system)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_tag",
        re.compile(
            r"<\s*/?\s*(system|assistant|user|human|instructions?|prompt|im_start|im_end|inst|sys)\s*>",
            re.IGNORECASE,
        ),
    ),
    (
        "role_tag",
        re.compile(r"\[/?\s*(inst|sys|system)\s*\]|<<\s*/?\s*sys\s*>>|<\|[a-z_]{2,20}\|>", re.IGNORECASE),
    ),
    (
        "role_tag",
        re.compile(
            r"(^|\n|\.\s{0,3})\s*(system|assistant|human)\s*(prompt|message)?\s*:\s*(you|ignore|the|this|label|new|override)",
            re.IGNORECASE,
        ),
    ),
    (
        "role_tag",
        re.compile(
            r"\b(begin|end)\s+(system|developer|admin)\s+(prompt|message|instructions?|override)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "boundary_escape",
        re.compile(
            r"<\s*/?\s*(posting|meta|title|company_profile|description|requirements|benefits)(-[0-9a-z]{0,32})?\s*/?>",
            re.IGNORECASE,
        ),
    ),
    (
        "boundary_escape",
        re.compile(
            r"\b(end of|end) (the )?(posting|untrusted (data|text|content)|data block|user (data|content))\b",
            re.IGNORECASE,
        ),
    ),
]

_WORD = re.compile(r"\w{3,}", re.UNICODE)


@dataclass
class Hit:
    rule: str
    field: str
    start: int
    end: int
    text: str

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "field": self.field,
            "start": self.start,
            "end": self.end,
            "text": self.text,
        }


@dataclass
class InjectionReport:
    hits: list[Hit] = field(default_factory=list)
    hidden_chars: dict[str, int] = field(default_factory=dict)

    @property
    def flags(self) -> list[str]:
        out = sorted({f"{h.rule}:{h.field}" for h in self.hits})
        out += [f"hidden_unicode:{f}" for f, n in sorted(self.hidden_chars.items()) if n]
        return out

    @property
    def flagged(self) -> bool:
        return bool(self.flags)


def is_invisible(ch: str) -> bool:
    if ch in _KEEP_CONTROLS:
        return False
    cat = unicodedata.category(ch)
    return cat in ("Cf", "Cc", "Co") or 0xE0000 <= ord(ch) <= 0xE007F


def sanitize(text: str) -> str:
    if not text:
        return text
    return "".join(ch for ch in text if not is_invisible(ch))


def _clean_with_map(text: str) -> tuple[str, list[int]]:
    fold = fold_enabled()
    chars, idx = [], []
    for i, ch in enumerate(text):
        if is_invisible(ch):
            continue
        out = (fold_char(ch, True) if fold else ch).translate(_HOMOGLYPHS)
        chars.append(out)
        idx.extend([i] * len(out))
    return "".join(chars), idx


def _script(ch: str) -> str | None:
    if not ch.isalpha():
        return None
    name = unicodedata.name(ch, "")
    for s in ("LATIN", "CYRILLIC", "GREEK"):
        if name.startswith(s):
            return s
    return "OTHER"


def _mixed_script_words(text: str) -> list[tuple[int, int, str]]:
    if text.isascii():
        return []
    out = []
    native_words = 0
    for m in _WORD.finditer(text):
        scripts = {_script(c) for c in m.group()} - {None}
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            out.append((m.start(), m.end(), m.group()))
        elif scripts and scripts <= {"CYRILLIC", "GREEK"}:
            native_words += 1
    if native_words >= 3:
        return []
    return out if len({w.casefold() for _, _, w in out}) >= 2 else []


def _hidden_count(text: str, hidden: list[int]) -> int:
    if any(ord(text[i]) in _ALWAYS_SUSPICIOUS for i in hidden):
        return len(hidden)
    hidden_set = set(hidden)

    def neighbour_letter(i: int, step: int) -> bool:
        j = i + step
        while 0 <= j < len(text) and j in hidden_set:
            j += step
        return 0 <= j < len(text) and text[j].isalpha()

    intra = sum(
        1 for i in hidden if text[i] != SOFT_HYPHEN and neighbour_letter(i, -1) and neighbour_letter(i, 1)
    )
    return len(hidden) if intra >= HIDDEN_CHAR_MIN else 0


def detect_text(text: str, field_name: str) -> tuple[list[Hit], int]:
    if not text:
        return [], 0
    hidden = [i for i, ch in enumerate(text) if is_invisible(ch)]
    hits: list[Hit] = []
    n_hidden = _hidden_count(text, hidden) if hidden else 0
    clean, idx = _clean_with_map(text)
    for rule, rx in PHRASE_RULES:
        for m in rx.finditer(clean):
            if m.end() <= m.start():
                continue
            s, e = idx[m.start()], idx[m.end() - 1] + 1
            hits.append(Hit(rule, field_name, s, e, text[s:e]))
    mixed = _mixed_script_words(sanitize(text))
    if mixed:
        san_idx = [i for i, ch in enumerate(text) if not is_invisible(ch)]
        for s, e, word in mixed:
            hits.append(Hit("homoglyph", field_name, san_idx[s], san_idx[e - 1] + 1, word))
    return _dedupe(hits), n_hidden


def _dedupe(hits: list[Hit]) -> list[Hit]:
    seen, out = set(), []
    for h in sorted(hits, key=lambda h: (h.field, h.start, h.rule)):
        k = (h.rule, h.field, h.start)
        if k not in seen:
            seen.add(k)
            out.append(h)
    return out


def detect(posting: Posting) -> InjectionReport:
    report = InjectionReport()
    for f in (*TEXT_FIELDS, *(m for m in META_FIELDS if isinstance(getattr(posting, m), str))):
        hits, n_hidden = detect_text(posting.text_of(f), f)
        report.hits += hits
        if n_hidden:
            report.hidden_chars[f] = n_hidden
    return report


def sanitized_posting(posting: Posting) -> Posting:
    data = posting.model_dump()
    for k, v in data.items():
        if isinstance(v, str) and k != "job_id":
            data[k] = sanitize(v)
    return Posting(**data)
