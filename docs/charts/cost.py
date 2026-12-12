import matplotlib.pyplot as plt

from style import BLUE, GREY, TEXT, TEXT2, badge, quiet, save

DESIGNS = [
    ("Opus on everything*", 16.85, 21.8),
    ("Haiku on everything", 0.53, 25.4),
    ("Cascade (chosen)", 5.45, 14.1),
    ("Cascade with fast path", 1.33, 7.5),
]


def render():
    labels = [d[0] for d in DESIGNS][::-1]
    colors = [BLUE if "chosen" in label else GREY for label in labels]
    fig, (left, right) = plt.subplots(1, 2, figsize=(7.2, 1.75), sharey=True, gridspec_kw={"wspace": 0.08})
    for ax, idx, title, fmt in ((left, 1, "Model cost, $ per 1,000 postings", "${:.2f}"),
                                (right, 2, "Held for human review, % of postings", "{:.1f}%")):
        values = [d[idx] for d in DESIGNS][::-1]
        ax.barh(labels, values, color=colors, height=0.55)
        for y, v in enumerate(values):
            ax.text(v + max(values) * 0.02, y, fmt.format(v), va="center", fontsize=8, color=TEXT)
        ax.set_title(title)
        ax.set_xlim(0, max(values) * 1.25)
        ax.set_xticks([])
        quiet(ax)
        ax.grid(False)
    left.tick_params(axis="y", labelsize=8.5)
    row = {d[0]: i for i, d in enumerate(DESIGNS[::-1])}
    badge(left, 5.45 + 4.6, row["Cascade (chosen)"], 1)
    badge(right, 14.1 + 6.5, row["Cascade (chosen)"], 2)
    badge(right, 25.4 + 6.5, row["Haiku on everything"], 3)
    badge(right, 7.5 + 6.5, row["Cascade with fast path"], 4)
    fig.text(0.0, -0.06, "Bedrock on-demand prices with prompt caching; review share at the real fraud rate (4.8%). "
             "*Measured on the tuning split; the others on the fixed set.",
             fontsize=7.5, color=TEXT2, transform=fig.transFigure)
    return save(fig, "cost")
