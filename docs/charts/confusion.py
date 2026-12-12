import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import LinearSegmentedColormap

from style import TEXT, TEXT2, badge, save

ROWS = ["fraudulent (100)", "legitimate (300)"]
COLS = ["VIOLATING", "NEEDS_REVIEW", "ALLOWED"]
COUNTS = np.array([[15, 82, 3], [0, 32, 268]])
BLUES = LinearSegmentedColormap.from_list("blues", ["#f3f8fe", "#84b9f3", "#1757ac"])


def render():
    share = COUNTS / COUNTS.sum(axis=1, keepdims=True)
    fig, ax = plt.subplots(figsize=(3.6, 1.6))
    ax.imshow(share, cmap=BLUES, vmin=0, vmax=1, aspect="auto")
    for i in range(2):
        for j in range(3):
            ax.text(j, i, str(COUNTS[i, j]), ha="center", va="center", fontsize=11, fontweight="bold",
                    color="white" if share[i, j] > 0.55 else TEXT)
    ax.set_xticks(range(3), COLS, fontsize=7.5)
    ax.set_yticks(range(2), ROWS, fontsize=8)
    ax.xaxis.tick_top()
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_xticks(np.arange(-0.5, 3), minor=True)
    ax.set_yticks(np.arange(-0.5, 2), minor=True)
    ax.grid(which="minor", color="white", linewidth=3)
    ax.tick_params(which="minor", length=0)
    ax.set_ylabel("gold", color=TEXT2)
    for n, (i, j) in enumerate(((1, 0), (0, 1), (1, 1), (0, 2)), start=1):
        badge(ax, j - 0.36, i - 0.28, n)
    return save(fig, "confusion")
