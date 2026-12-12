import matplotlib.pyplot as plt

from style import BLUE, GREY, TEXT, TEXT2, badge, quiet, save

CONFIGS = [
    ("Cascade (chosen)", 0.847, 0.805, 0.890, 14.1),
    ("Cascade without precedents", 0.805, 0.763, 0.848, 17.6),
    ("Cascade with fast path (not allowed*)", 0.933, 0.898, 0.962, 7.5),
    ("Haiku on everything", 0.515, 0.443, 0.582, 25.4),
    ("Classifier alone (not allowed*)", 0.919, 0.883, 0.955, 2.5),
]


def render():
    rows = CONFIGS[::-1]
    labels = [r[0] for r in rows]
    colors = [BLUE if "chosen" in r[0] else GREY for r in rows]
    fig, (left, right) = plt.subplots(1, 2, figsize=(7.2, 2.0), sharey=True,
                                      gridspec_kw={"wspace": 0.08, "width_ratios": [1.5, 1]})
    for y, (r, c) in enumerate(zip(rows, colors)):
        left.plot([r[2], r[3]], [y, y], color=c if c == BLUE else "#9a9a9a", linewidth=2, solid_capstyle="round")
        left.scatter([r[1]], [y], s=42, color=c if c == BLUE else "#9a9a9a", zorder=3, edgecolor="white", linewidth=1.5)
        left.text(r[3] + 0.012, y, f"{r[1]:.3f}", va="center", fontsize=8, color=TEXT)
    for y, r in enumerate(rows):
        badge(left, r[2], y, len(rows) - y, dx=-12)
    left.set_xlim(0.38, 1.0)
    left.set_title("Caught F1, fraud class, with 95% interval")
    quiet(left)
    values = [r[4] for r in rows]
    right.barh(labels, values, color=colors, height=0.55)
    for y, v in enumerate(values):
        right.text(v + 0.6, y, f"{v:.1f}%", va="center", fontsize=8, color=TEXT)
    right.set_xlim(0, 32)
    right.set_xticks([])
    right.set_title("Held for review")
    quiet(right)
    right.grid(False)
    fig.text(0.0, -0.11, "F1 counts a hold as caught. Review share at the real fraud rate (4.84%). Fixed set: 400 postings, 100 frauds.\n"
             "* The classifier sets most labels with no policy section or quote, which the brief does not allow.", fontsize=7.5, color=TEXT2,
             transform=fig.transFigure)
    return save(fig, "quality")
