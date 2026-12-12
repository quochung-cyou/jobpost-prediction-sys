import matplotlib.pyplot as plt

from style import ALLOWED, REVIEW, REVIEW_LIGHT, TEXT2, VIOLATING, badge, save, segments

ROWS = [
    ("100 frauds", [(15, VIOLATING, "removed 15\n(quote)"), (46, REVIEW, "held 46:\n§5 alone"),
                    (36, REVIEW_LIGHT, "held 36: no\nsection proven"), (3, ALLOWED, "")]),
    ("300 legitimate", [(0, VIOLATING, ""), (28, REVIEW, "held 28\n§5 alone"), (4, REVIEW_LIGHT, ""),
                        (268, ALLOWED, "published 268")]),
]


def render():
    fig, axes = plt.subplots(2, 1, figsize=(7.2, 1.9), gridspec_kw={"hspace": 0.7})
    for ax, (name, parts) in zip(axes, ROWS):
        segments(ax, 0, parts, height=0.7)
        ax.set_xlim(0, sum(p[0] for p in parts) * 1.27)
        ax.set_yticks([0], [name], fontsize=8.5)
        ax.set_xticks([])
        for s in ax.spines.values():
            s.set_visible(False)
    axes[0].text(102, 0, "3 missed\n(ALLOWED)", va="center", fontsize=7.6, color=TEXT2)
    axes[1].text(306, 0, "0 removed\n4 held: other", va="center", fontsize=7.6, color=TEXT2)
    for ax, x, n in ((axes[0], 7.5, 1), (axes[0], 38, 2), (axes[0], 79, 3), (axes[0], 99.5, 4), (axes[1], 14, 5)):
        badge(ax, x, 0.6, n)
    return save(fig, "gap")
