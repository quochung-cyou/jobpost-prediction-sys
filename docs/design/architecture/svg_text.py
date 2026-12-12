from __future__ import annotations

import html
import re
import sys
from collections import Counter

TEXT = re.compile(r"<text ([^>]*)>([^<]*)</text>")
ATTR = re.compile(r'([\w:-]+)="([^"]*)"')
LINE_KEYS = ("fill", "font-size", "font-family")
DROP_KEYS = ("x", "y", "textLength", "lengthAdjust")


def _attrs(raw: str) -> dict[str, str]:
    return dict(ATTR.findall(raw))


_EM = {
    " ": 0.26, "\u00a0": 0.26, ",": 0.32, ".": 0.32, ";": 0.34, ":": 0.34, "(": 0.39, ")": 0.39,
    "[": 0.39, "]": 0.39, "/": 0.34, "-": 0.36, "'": 0.27, "!": 0.40, "|": 0.34, "&": 0.78,
}


def _width(a: dict[str, str], text: str) -> float:
    if "textLength" in a:
        return float(a["textLength"])
    size = float(a.get("font-size", "14"))
    return sum(_EM.get(c, 0.62) for c in html.unescape(text)) * size


def _gap(prev: dict[str, str], pbody: str, a: dict[str, str]) -> float:
    return float(a["x"]) - (float(prev["x"]) + _width(prev, pbody))


def _lines(s: str) -> list[list[tuple[int, int, dict[str, str], str]]]:
    runs: list[list[tuple[int, int, dict[str, str], str]]] = []
    cur: list[tuple[int, int, dict[str, str], str]] = []
    for m in TEXT.finditer(s):
        a, body = _attrs(m.group(1)), m.group(2)
        if "x" not in a or "y" not in a:
            if cur:
                runs.append(cur)
            cur = []
            continue
        if cur:
            pend, pa, pbody = cur[-1][1], cur[-1][2], cur[-1][3]
            same = (
                pend == m.start()
                and a["y"] == pa["y"]
                and all(a.get(k) == pa.get(k) for k in LINE_KEYS)
            )
            starts_after = float(a["x"]) >= float(pa["x"]) - 0.01
            if same and starts_after and _gap(pa, pbody, a) <= 0.5 * float(a.get("font-size", "14")):
                cur.append((m.start(), m.end(), a, body))
                continue
            runs.append(cur)
        cur = [(m.start(), m.end(), a, body)]
    if cur:
        runs.append(cur)
    return runs


def rewrite(s: str) -> str:
    runs = _lines(s)
    if not any("textLength" in a or len(run) > 1 for run in runs for _, _, a, _ in run):
        return s
    starts = Counter(round(float(run[0][2]["x"]), 2) for run in runs if run[0][3].strip())
    out, pos = [], 0
    for run in runs:
        first, last = run[0], run[-1]
        x0 = float(first[2]["x"])
        x1 = max(float(a["x"]) + _width(a, b) for _, _, a, b in run)
        x1 = max(x1, x0)
        left = starts[round(x0, 2)] > 1
        line = {k: first[2][k] for k in LINE_KEYS if k in first[2]}
        head = [f'x="{x0:.3f}"' if left else f'x="{(x0 + x1) / 2:.3f}"', f'y="{first[2]["y"]}"']
        head += [f'{k}="{v}"' for k, v in line.items()]
        if not left:
            head.append('text-anchor="middle"')
        head.append('xml:space="preserve"')
        pieces: list[list] = []
        prev = None
        for _, _, a, body in run:
            if prev is not None and _gap(prev[0], prev[1], a) > 0.15 * float(a.get("font-size", "14")):
                if not prev[1].endswith(" ") and not body.startswith(" "):
                    body = " " + body
            prev = (a, body)
            own = " ".join(f'{k}="{v}"' for k, v in a.items() if k not in DROP_KEYS and k not in LINE_KEYS)
            if pieces and pieces[-1][0] == own:
                pieces[-1][1] += body
            else:
                pieces.append([own, body])
        words = [f"<tspan {own}>{body}</tspan>" if own else body for own, body in pieces]
        out.append(s[pos:first[0]])
        out.append(f"<text {' '.join(head)}>{''.join(words)}</text>")
        pos = last[1]
    out.append(s[pos:])
    return re.sub(r' lengthAdjust="[^"]*"', "", "".join(out))


def main(paths: list[str]) -> int:
    for p in paths:
        with open(p, encoding="utf-8") as f:
            s = f.read()
        t = rewrite(s)
        if "textLength=" in t or "lengthAdjust=" in t:
            print(f"{p}: textLength left", file=sys.stderr)
            return 1
        with open(p, "w", encoding="utf-8") as f:
            f.write(t)
        print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
