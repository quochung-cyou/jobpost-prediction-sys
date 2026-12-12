from __future__ import annotations

import re

import pytest

from labeler import REPO_ROOT

TOKENS = REPO_ROOT / "web" / "src" / "styles" / "tokens.css"
AA = 4.5
THEMES = ("light", "dark")

PAIRS = [
    ("foreground", "background", "body text"),
    ("foreground", "card", "text on a card or panel"),
    ("foreground", "popover", "menus, popovers, dialogs, toasts"),
    ("foreground", "muted", "text on quiet fills (group headings)"),
    ("muted-foreground", "background", "secondary text, table headers, captions"),
    ("muted-foreground", "card", "secondary text on a panel"),
    ("muted-foreground", "popover", "descriptions in dialogs and menus"),
    ("muted-foreground", "muted", "counts on group headings, key caps"),
    ("primary-foreground", "primary", "primary button"),
    ("secondary-foreground", "secondary", "secondary button, count chips"),
    ("accent-foreground", "accent", "hovered menu item"),
    ("sidebar-foreground", "sidebar", "sidebar items"),
    ("sidebar-foreground", "sidebar-accent", "hovered or current sidebar item"),
    ("sidebar-muted-foreground", "sidebar", "sidebar captions, the ledger's labels"),
    ("sidebar-muted-foreground", "sidebar-accent", "badge on the current sidebar item"),
    ("brand", "background", "links, the docket-ink accent"),
    ("brand", "brand-soft", "selected facet, the current choice"),
    ("brand-foreground", "brand", "the § mark"),
    ("foreground", "brand-soft", "text of the selected queue row"),
    ("muted-foreground", "brand-soft", "secondary text of the selected queue row"),
    ("violating-solid-fg", "violating-solid", "VIOLATING badge, destructive button"),
    ("allowed", "allowed-soft", "ALLOWED badge"),
    ("review", "review-soft", "NEEDS_REVIEW badge, an older policy version"),
    ("archived", "archived-soft", "archived policy badge"),
    ("violating", "background", "overturned review mark"),
    ("ok", "background", "confirmed review mark, healthy status"),
    ("review", "background", "low-confidence meter"),
    ("hint", "background", "tier-0 hints"),
    ("danger", "background", "errors, high-risk meter"),
    ("danger", "danger-soft", "problem lists, the injection pill"),
    ("foreground", "danger-soft", "text inside a problem list"),
    ("warn", "background", "degraded status"),
    ("warn", "warn-soft", "warnings"),
    ("foreground", "warn-soft", "text inside a warning (quotes not highlighted on the case)"),
    ("muted-foreground", "warn-soft", "offsets inside a warning"),
    ("ok", "ok-soft", "passed checks"),
    ("info", "background", "running jobs"),
    ("info", "info-soft", "information notes"),
] + [
    pair
    for n in range(9)
    for pair in (
        (f"s{n}", f"s{n}-bg", f"section §{n} chip"),
        (f"s{n}", "background", f"section §{n} id in text, evidence tag"),
        ("foreground", f"s{n}-bg", f"posting text inside a §{n} highlight"),
    )
]


def tokens(theme: str) -> dict[str, str]:
    text = TOKENS.read_text(encoding="utf-8")
    blocks = {m[1]: m[2] for m in re.finditer(r"(:root|\.dark)\s*\{([^}]*)\}", text)}
    read = lambda block: {m[1]: m[2].lower() for m in re.finditer(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})\b", block)}
    out = read(blocks[":root"])
    if theme == "dark":
        out |= read(blocks[".dark"])
    return out


def luminance(hex_colour: str) -> float:
    rgb = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_dark_overrides_every_colour():
    text = TOKENS.read_text(encoding="utf-8")
    blocks = {m[1]: m[2] for m in re.finditer(r"(:root|\.dark)\s*\{([^}]*)\}", text)}
    names = lambda block: set(re.findall(r"--([\w-]+):\s*#[0-9a-fA-F]{6}\b", block))
    missing = names(blocks[":root"]) - names(blocks[".dark"])
    assert not missing, f"no dark value for {sorted(missing)}"


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize(("fg", "bg", "where"), PAIRS, ids=[f"{f}-on-{b}" for f, b, _ in PAIRS])
def test_pair_meets_aa(theme: str, fg: str, bg: str, where: str) -> None:
    t = tokens(theme)
    a = fg if fg.startswith("#") else t[fg]
    b = bg if bg.startswith("#") else t[bg]
    ratio = contrast(a, b)
    assert ratio >= AA, f"{theme}: {fg} on {bg} ({where}): {ratio:.2f}:1 < {AA}:1"
