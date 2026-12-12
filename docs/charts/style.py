from pathlib import Path

import matplotlib

matplotlib.use("svg")
import matplotlib.pyplot as plt  # noqa: E402

BLUE = "#257de0"
ORANGE = "#f47230"
GREY = "#c4c4c4"
TEXT = "#191919"
TEXT2 = "#666666"
GRID = "#e8e8e8"
OUT = Path(__file__).resolve().parent.parent / "figures"

plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 8.5, "text.color": TEXT,
    "axes.edgecolor": GRID, "axes.labelcolor": TEXT2, "axes.titlesize": 9, "axes.titleweight": "bold",
    "axes.titlelocation": "left", "axes.titlepad": 8, "axes.spines.top": False, "axes.spines.right": False,
    "xtick.color": TEXT2, "ytick.color": TEXT, "xtick.major.size": 0, "ytick.major.size": 0,
    "svg.fonttype": "path", "figure.dpi": 100,
})


def quiet(ax, grid_axis="x"):
    ax.grid(axis=grid_axis, color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)


def save(fig, name):
    OUT.mkdir(exist_ok=True)
    path = OUT / f"chart-{name}.svg"
    fig.savefig(path, bbox_inches="tight", pad_inches=0.05, transparent=False, facecolor="white")
    plt.close(fig)
    return path

VIOLATING = "#ec4647"
REVIEW = "#f2a600"
REVIEW_LIGHT = "#f8d27a"
ALLOWED = "#00a37a"


def segments(ax, y, parts, height=0.5, total=None):
    left = 0
    total = total or sum(p[0] for p in parts)
    for count, colour, label in parts:
        if count == 0:
            continue
        ax.barh(y, count, left=left, color=colour, height=height, edgecolor="white", linewidth=2)
        if count / total > 0.07:
            ax.text(left + count / 2, y, label, ha="center", va="center", fontsize=7.6, color=TEXT)
        left += count


RING = "#6d28d9"


def badge(ax, x, y, n, dx=0):
    ax.annotate(str(n), (x, y), xytext=(dx, 0), textcoords="offset points", ha="center", va="center",
                fontsize=7.5, fontweight="bold", color="white",
                bbox={"boxstyle": "circle,pad=0.25", "fc": RING, "ec": "none"}, annotation_clip=False, zorder=5)
