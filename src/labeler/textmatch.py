from __future__ import annotations

import os
import re
import re._parser as sre_parse
import unicodedata
import warnings
from functools import lru_cache

import re2

FOLD_ENV = "LABELER_UNICODE_FOLD"
FOLD_DEFAULT = True
REPLACEMENT = "\ufffd"


class HintPatternError(ValueError):
    ...


def _options() -> re2.Options:
    o = re2.Options()
    o.case_sensitive = False
    o.log_errors = False
    o.never_capture = True
    return o


def _syntax_differences(pattern: str) -> list[str]:
    problems: list[str] = []
    i, n = 0, len(pattern)
    in_class = False
    class_start = -1
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            if c == "[" and pattern.startswith(("[:", "[=", "[."), i):
                problems.append(f"POSIX class {pattern[i:i + 2]}... at position {i} (RE2 reads a class, Python a set of characters)")
            if c == "]" and i > class_start + 1 and not (i == class_start + 2 and pattern[class_start + 1] == "^"):
                in_class = False
        elif c == "[":
            in_class, class_start = True, i
        elif c == "{" and re.match(r"\{,\d+\}", pattern[i:]):
            problems.append(f"{{,n}} at position {i} (Python reads 0 to n repeats, RE2 the literal text)")
        i += 1
    return problems


def check_hint(pattern: str) -> None:
    if not isinstance(pattern, str) or not pattern:
        raise HintPatternError("a hint pattern must be a non-empty string")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            parsed = sre_parse.parse(pattern, re.IGNORECASE)
    except (re.error, FutureWarning, DeprecationWarning) as exc:
        raise HintPatternError(f"not a valid regular expression: {exc}") from None
    try:
        re2.compile(pattern, _options())
    except re2.error as exc:
        detail = exc.args[0].decode() if exc.args and isinstance(exc.args[0], bytes) else str(exc)
        raise HintPatternError(f"not supported by the linear-time matcher (RE2): {detail}") from None
    problems = _syntax_differences(pattern)
    if problems:
        raise HintPatternError("reads differently in RE2 and Python: " + "; ".join(problems))
    unmatchable = sorted({c for c in pattern if not c.isascii() and fold_char(c, True) != c.lower()})
    if unmatchable:
        forms = ", ".join(f"{c!r} (write {fold_char(c, True)!r})" for c in unmatchable)
        raise HintPatternError(f"hints match an NFKC, case-folded copy of the text, which never contains {forms}")
    if parsed.getwidth()[0] == 0:
        raise HintPatternError("can match the empty string; a hint must match at least one character")


@lru_cache(maxsize=4096)
def compile_hint(pattern: str):
    check_hint(pattern)
    return re2.compile(pattern, _options())


def fold_enabled() -> bool:
    raw = os.environ.get(FOLD_ENV, "").strip().lower()
    if not raw:
        return FOLD_DEFAULT
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise ValueError(f"{FOLD_ENV} must be on/off, got {raw!r}")


def fold_char(ch: str, fold: bool) -> str:
    if 0xD800 <= ord(ch) <= 0xDFFF:
        return REPLACEMENT
    n = unicodedata.normalize("NFKC", ch)
    return n.casefold() if fold else n


def hint_subject(text: str, fold: bool | None = None) -> tuple[str, list[int] | None]:
    if text.isascii():
        return text, None
    return _subject(text, fold_enabled() if fold is None else fold)


@lru_cache(maxsize=256)
def _subject(text: str, fold: bool) -> tuple[str, list[int]]:
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        n = fold_char(ch, fold)
        out.append(n)
        index.extend([i] * len(n))
    return "".join(out), index


def map_span(index: list[int] | None, start: int, end: int) -> tuple[int, int]:
    if index is None:
        return start, end
    return index[start], index[end - 1] + 1


def hint_search(pattern: str, text: str) -> bool:
    return bool(text) and compile_hint(pattern).search(hint_subject(text)[0]) is not None
