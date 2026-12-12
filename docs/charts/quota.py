import matplotlib.pyplot as plt
import numpy as np

from style import BLUE, ORANGE, TEXT, badge, quiet, save

SCENARIOS = ["today, average\n2.3 postings/s", "today, 5x peak\n11.6/s", "10x growth, average\n23.1/s",
             "10x growth, 5x peak\n116/s"]
HAIKU = [9.1, 45.3, 90.5, 453]
OPUS = [0.7, 3.6, 7.1, 35.5]


def render():
    y = np.arange(len(SCENARIOS))[::-1]
    fig, ax = plt.subplots(figsize=(7.2, 2.2))
    h = 0.34
    ax.barh(y + h / 2 + 0.02, HAIKU, height=h, color=BLUE, label="Haiku 5.5 (tier 1, every posting)")
    ax.barh(y - h / 2 - 0.02, OPUS, height=h, color=ORANGE, label="Opus 5.5 (tier 2, escalations)")
    for yy, a, b in zip(y, HAIKU, OPUS):
        for v, yv in ((a, yy + h / 2 + 0.02), (b, yy - h / 2 - 0.02)):
            ax.text(v + 6, yv, f"{v:g}%", va="center", fontsize=8, color=TEXT, zorder=4,
                    bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.6})
    ax.axvline(100, color=TEXT, linewidth=1, linestyle=(0, (3, 2)), zorder=2)
    ax.text(103, y[-1] - 0.5, "quota (100%)", fontsize=7.5, color=TEXT, va="center")
    ax.set_yticks(y, SCENARIOS, fontsize=8)
    ax.set_xlim(0, 520)
    ax.set_xticks([0, 100, 200, 300, 400, 500], ["0", "100%", "200%", "300%", "400%", "500%"])
    quiet(ax)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, frameon=False, fontsize=7.5, borderaxespad=0)
    ax.set_title("Share of the per-minute token quota used", pad=22)
    up = h / 2 + 0.02
    badge(ax, HAIKU[1] + 52, y[1] + up, 1)
    badge(ax, HAIKU[2] + 52, y[2] + up, 2)
    badge(ax, OPUS[3] + 52, y[3] - up, 3)
    return save(fig, "quota")
