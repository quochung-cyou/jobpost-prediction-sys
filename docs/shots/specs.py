from dataclasses import dataclass, field

MAIN = {"x": 256, "y": 56, "width": 1184, "height": 600}
RIGHT = {"x": 967, "y": 232, "width": 473, "height": 0}


ROUTE_CSS = "ol { list-style: none; }"


@dataclass
class Shot:
    name: str
    hash: str
    clip: dict
    marks: list = field(default_factory=list)
    tab: str | None = None
    css: str = ""
    mock: bool = False
    ready: str = "h1"
    height: int = 900
    click: str | None = None


def ring(n, *parts, pad=5, badge="tl"):
    return {"n": n, "parts": [list(p) for p in parts], "pad": pad, "badge": badge}


SHOTS = [
    Shot("case-3191", "#/case/3191", MAIN, [
        ring(1, ("h1 mark", "", "all")),
        ring(2, ("*", ["COMPANY PROFILE", "Not given"]), badge="tl"),
        ring(3, ("div", ["Agent", "Violating"]), ("div", "Cites"), badge="tl"),
        ring(4, ("h3", "EVIDENCE"), ("li", "earn up to $2500"), badge="tl"),
    ]),
    Shot("route-3191", "#/case/3191", {**RIGHT, "height": 172}, [
        ring(1, ("li", "Tier 0 scored it"), pad=2, badge="l"),
        ring(2, ("li", "Haiku 5.5 read"), pad=2, badge="l"),
        ring(3, ("li", "No escalation trigger"), ("li", "Final label"), pad=2, badge="l"),
    ], tab="Route", css=ROUTE_CSS),
    Shot("route-89", "#/case/89", {**RIGHT, "height": 212}, [
        ring(1, ("li", "Haiku 5.5 read"), pad=2, badge="l"),
        ring(2, ("li", "Sent to tier 2"), pad=2, badge="l"),
        ring(3, ("li", "Opus 5.5 re-read"), ("li", "Final label"), pad=2, badge="l"),
    ], tab="Route", css=ROUTE_CSS),
    Shot("route-662", "#/case/662", {**RIGHT, "height": 232}, [
        ring(1, ("li", "Tier 0 scored it"), pad=2, badge="l"),
        ring(2, ("li", "Haiku 5.5 read"), ("li", "Opus 5.5 re-read"), pad=2, badge="l"),
        ring(3, ("li", "Final label"), pad=2, badge="l"),
    ], tab="Route", css=ROUTE_CSS),
    Shot("queue", "#/queue?sort=risk_desc", {"x": 256, "y": 56, "width": 1184, "height": 560}, [
        ring(1, ("tr", "NEEDS REVIEW"), pad=2, badge="l"),
        ring(2, ("button", "Label"), ("button", "Section"), badge="tl"),
        ring(3, ("th", "Risk"), badge="tl"),
    ]),
    Shot("policy-edit", "#/policies/v2/edit", {"x": 256, "y": 400, "width": 1184, "height": 630}, [
        ring(1, ("*", ["§6", "Work-from-home task bait", "2 hints"]), badge="tl"),
        ring(2, ("*", ["When only this section applies", "Needs review"]), badge="tl"),
        ring(3, ("*", ["Test §6", "Pick a recorded posting"]), badge="tl"),
    ], click="Work-from-home task bait", height=1200),
    Shot("dryrun", "#/policies/v2/dryrun", {"x": 256, "y": 410, "width": 1184, "height": 570}, [
        ring(1, ("*", ["Labels changed", "40 of 142"]), pad=2, badge="tl"),
        ring(2, ("*", ["Label moves", "11"]), badge="tl"),
        ring(3, ("tr", "Flagged recall"), pad=1, badge="l"),
        ring(4, ("tr", "Strict recall"), pad=1, badge="l"),
        ring(5, ("*", ["Cost", "$4.72"]), pad=2, badge="tl"),
    ], mock=True, ready="[data-slot=dry-run][data-status=done]", height=1400),
]
