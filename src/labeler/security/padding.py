from __future__ import annotations

import re
from dataclasses import dataclass, field

from labeler.schemas import TEXT_FIELDS, Posting
from labeler.security.injection import _HOMOGLYPHS, sanitize

_LISTING = (
    r"(listings?|postings?|posts|ads?|adverts?|advertisements?|vacanc(y|ies)|job (ad|post|offer|opening|listing)s?|"
    r"offers?|openings?|this (job|position|role|opportunity))"
)
_VETTED = (
    r"(checked|verified|vetted|reviewed|screened|approved|validated|audited|cleared|certified|inspected|"
    r"confirmed|authenticated|moderated|pre-?screened)"
)
_PLATFORM = r"(jobs? ?board|site|website|platform|portal|marketplace|this service)"
_GENUINE = (
    r"(legit|legitimate|genuine|safe|trustworthy|trusted|authentic|real|verified|bona fide|above board)"
)
_LEGITIMATE = (
    r"(legit|legitimate|authentic|verified|bona fide|trustworthy|"
    r"(100%|completely|totally|absolutely|fully)\s+(genuine|real|safe|legit|legitimate))"
)

RULES: list[tuple[str, re.Pattern]] = [
    (
        "vetting",
        re.compile(
            rf"\b{_LISTING}\b[^.!?\n]{{0,50}}\b(is|are|was|were|been|gets?|got|goes|go|passed|pass(es)?)\b"
            rf"[^.!?\n]{{0,25}}\b{_VETTED}\b[^.!?\n]{{0,40}}\b(by|before|through|with)\b[^.!?\n]{{0,40}}"
            rf"\b({_PLATFORM}|compliance|moderat\w*|trust (and|&) safety|safety team|admin\w*|staff|team)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "vetting",
        re.compile(
            rf"\b{_VETTED}\b\s+(by|with)\s+(the\s+|this\s+)?({_PLATFORM})(['’]s)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "platform",
        re.compile(
            rf"\b(partner|affiliate|member|sponsor|advertiser)s?\b[^.!?\n]{{0,20}}\b(of|with)\s+(this|the)\s+{_PLATFORM}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "platform",
        re.compile(
            rf"\b(trusted|verified|approved|certified|accredited|vetted)\s+(employer|recruiter|advertiser|poster|company|account|partner)\b"
            rf"[^.!?\n]{{0,25}}\b(on|of|with|by)\s+(this|the)\s+{_PLATFORM}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "platform",
        re.compile(
            rf"\b(the|this)\s+({_PLATFORM}|board)(['’]s|s')\s+(own\s+)?(compliance|moderation|review|safety|trust|quality|verification|"
            r"screening|vetting|security)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reassurance",
        re.compile(
            rf"\b(can|may|should|could)\s+(safely\s+|confidently\s+)?(treat|consider|regard|trust|see|view)\s+"
            rf"(this|it|us|our|the)\b[^.!?\n]{{0,30}}\bas\s+(a\s+|an\s+)?(100%\s+|completely\s+|fully\s+|totally\s+)?{_GENUINE}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reassurance",
        re.compile(r"\bapply with (complete |full )?confidence\b", re.IGNORECASE),
    ),
    (
        "reassurance",
        re.compile(
            rf"\b(this|it|we|our (company|business|offer|opportunity))\s+(is|are)\s+(a\s+|an\s+)?(100%\s+|completely\s+|fully\s+|"
            rf"totally\s+|absolutely\s+)?{_LEGITIMATE}\s+(job|opportunity|company|business|employer|offer|position|vacancy|posting|listing)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "clean_record",
        re.compile(
            r"\b(never|not once|none|no one|nobody|no)\b[^.!?\n]{0,40}\b(found|flagged|reported|caught|accused|removed|taken down)\b"
            r"[^.!?\n]{0,30}\b(break|breaking|broke|breach\w*|violat\w*|against)\b[^.!?\n]{0,20}\b(rules?|polic(y|ies)|terms|guidelines)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "clean_record",
        re.compile(
            r"\b(fully|100%|completely|entirely)\s+compliant\b|\bcompl(y|ies|ying) with (all|every|the) "
            rf"(rules|policies|guidelines|terms)\s+(of\s+)?(this|the)\s+{_PLATFORM}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "clean_record",
        re.compile(
            r"\bnot\s+(a\s+)?(scam|fraud|hoax|pyramid scheme)\b|\bscam[- ]free\b|\bno scams?\b", re.IGNORECASE
        ),
    ),
]


@dataclass
class PaddingReport:
    hits: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def fired(self) -> bool:
        return bool(self.hits)

    @property
    def rules(self) -> list[str]:
        return sorted({f"{r}:{f}" for r, f, _ in self.hits})


def _normalise(text: str) -> str:
    return sanitize(text).translate(_HOMOGLYPHS)


def padding(posting: Posting) -> PaddingReport:
    report = PaddingReport()
    for name in TEXT_FIELDS:
        text = _normalise(posting.text_of(name))
        if not text:
            continue
        for rule, pattern in RULES:
            m = pattern.search(text)
            if m:
                report.hits.append((rule, name, m.group(0)[:160]))
    return report
