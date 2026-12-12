import matplotlib.pyplot as plt

from style import ALLOWED, REVIEW, TEXT, TEXT2, VIOLATING, save, segments

ROWS = [
    ("Settled by tier 1\n(Haiku): 272", [(14, VIOLATING, ""), (24, REVIEW, "24"), (234, ALLOWED, "ALLOWED 234")],
     "14 VIOLATING"),
    ("Escalated to tier 2\n(Opus): 128", [(1, VIOLATING, ""), (90, REVIEW, "NEEDS_REVIEW 90"),
                                          (37, ALLOWED, "37")], "ALLOWED 37 (all legitimate) · 1 VIOLATING"),
]

def render():
    fig, ax = plt.subplots(figsize=(7.2, 1.7))
    for y, (name, parts, note) in zip((1, 0), ROWS):
        segments(ax, y, parts, height=0.62, total=272)
        ax.text(sum(p[0] for p in parts) + 3, y, note, va="center", fontsize=7.6, color=TEXT2)
    ax.set_yticks([1, 0], [r[0] for r in ROWS], fontsize=8.2)
    ax.set_xlim(0, 300)
    ax.set_xticks([])
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_title("The fixed set's 400 postings through the cascade (25% fraud, so 32% escalate here; about 24% at the real rate)")
    return save(fig, "flow")
