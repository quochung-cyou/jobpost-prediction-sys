import matplotlib.pyplot as plt

from style import BLUE, GREY, TEXT, TEXT2, badge, quiet, save

ROWS = [
    ("Human review (28,640 a day, 1.5 min, $30/h)", 644_400),
    ("Models, live traffic", 32_684),
    ("Models, four single-section re-labels", 25_715),
    ("Images and links (budgeted, not built)", 2_899),
    ("Infrastructure", 2_054),
]


def render():
    labels = [r[0] for r in ROWS][::-1]
    values = [r[1] for r in ROWS][::-1]
    fig, ax = plt.subplots(figsize=(7.2, 1.75))
    ax.barh(labels, values, color=[BLUE if v == max(values) else GREY for v in values], height=0.55)
    for y, v in enumerate(values):
        ax.text(v + 8_000, y, f"${v:,.0f}", va="center", fontsize=8, color=TEXT)
    ax.set_xlim(0, max(values) * 1.25)
    ax.set_xticks([])
    quiet(ax)
    ax.grid(False)
    badge(ax, values[-1], len(values) - 1, 1, dx=58)
    badge(ax, values[-2], len(values) - 2, 2, dx=50)
    ax.set_title("The cascade per month at 200,000 postings a day: $707,752, 91% of it analyst time")
    fig.text(0.0, -0.08, "Review time and hourly rate are assumptions; the rest is measured or priced from the "
             "AWS price list.", fontsize=7.5, color=TEXT2, transform=fig.transFigure)
    return save(fig, "monthly")
