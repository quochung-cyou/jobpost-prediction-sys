from __future__ import annotations

import argparse
import contextlib
import functools
import http.server
import json
import sys
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from labeler import REPO_ROOT

STATIC_DIR = REPO_ROOT / "src" / "labeler" / "ui" / "static"
CURATED_DIR = Path(__file__).with_name("fixtures") / "curated"
VIEWPORTS = {"1440": (1440, 900), "1280": (1280, 800)}
CHROMIUM_ARGS = ["--disable-gpu", "--use-gl=swiftshader"]


class _Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map: ClassVar[dict[str, str]] = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript",
        ".mjs": "text/javascript",
        ".css": "text/css",
        ".json": "application/json",
        ".svg": "image/svg+xml",
        ".woff2": "font/woff2",
    }

    def __init__(self, *args: Any, mock_dir: Path | None = None, **kwargs: Any) -> None:
        self.mock_dir = mock_dir
        super().__init__(*args, **kwargs)

    def translate_path(self, path: str) -> str:
        rel = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
        if self.mock_dir is not None and rel.startswith("/mock/") and "/" not in rel[len("/mock/"):]:
            return str(self.mock_dir / rel[len("/mock/"):])
        return super().translate_path(path)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@contextlib.contextmanager
def serve_static(root: Path = STATIC_DIR, mock_dir: Path | None = None) -> Iterator[str]:
    handler = functools.partial(_Handler, directory=str(root), mock_dir=mock_dir)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def browser() -> Iterator[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(args=CHROMIUM_ARGS)
        try:
            yield b
        finally:
            b.close()


def settle(page: Any, timeout: float = 15000) -> None:
    page.wait_for_function("() => window.__docket && window.__docket.ready()", timeout=timeout)
    page.evaluate("() => document.fonts.ready.then(() => true)")
    page.wait_for_timeout(250)


@dataclass
class Screen:
    name: str
    hash: str
    note: str
    action: Callable[[Any], None] | None = None
    full_page: bool = False
    wait_for: str | None = None
    tags: set[str] = field(default_factory=set)
    live: str | None = ""
    expect: tuple[str, ...] = ()
    mock: bool = True
    default: bool = True


def _press(key: str) -> Callable[[Any], None]:
    def run(page: Any) -> None:
        page.keyboard.press(key)
        page.wait_for_timeout(300)

    return run


def _queue_select(page: Any) -> None:
    page.wait_for_selector("tr[data-id]")
    for _ in range(3):
        page.keyboard.press("j")
    page.wait_for_timeout(200)


def _section_facet(page: Any) -> None:
    page.wait_for_selector("tr[data-id]")
    page.click("[data-facet=section]")
    page.wait_for_selector("[data-facet-menu=section] [data-option]")
    page.wait_for_timeout(250)


def _quick_confirm(page: Any) -> None:
    page.wait_for_selector("tr[data-id]")
    index = page.evaluate("() => window.__docket.state.queue.rows.findIndex((r) => r.label === 'ALLOWED')")
    page.keyboard.press("g")
    for _ in range(index):
        page.keyboard.press("j")
    page.keyboard.press("2")
    page.wait_for_selector("[data-sonner-toast]")
    page.wait_for_timeout(300)


def _case_step(page: Any) -> None:
    page.keyboard.press("n")
    page.keyboard.press("n")
    page.wait_for_timeout(700)


def _case_hover(page: Any) -> None:
    page.locator("[data-field=description] mark[data-slot=ev]").first.hover()
    page.wait_for_selector("[data-slot=section-card]")
    page.wait_for_timeout(250)


def _tab(name: str) -> Callable[[Any], None]:
    def run(page: Any) -> None:
        page.get_by_role("tab", name=name).click()
        page.wait_for_timeout(250)

    return run


def _case_refusal(page: Any) -> None:
    page.locator("form[data-form=review] button[type=submit]").click()
    page.wait_for_selector("form[data-form=review] [role=alert]")
    page.wait_for_timeout(200)


def _act_as(page: Any) -> None:
    page.click("[data-action=act-as]")
    page.wait_for_selector("[data-dialog=act-as]")
    page.wait_for_timeout(250)


BREAK_YAML_JS = """() => {
  const ta = document.querySelector('textarea[aria-label="Policy YAML"]');
  ta.value = ta.value.replace(/alone: VIOLATING/, 'alone: MAYBE')
                     .replace(/(hints:[ \\t]*\\n[ \\t]*- '?)/, '$1(unclosed ');
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}"""


def _policy_error(page: Any) -> None:
    page.wait_for_selector("textarea[aria-label='Policy YAML']")
    page.evaluate(BREAK_YAML_JS)
    page.wait_for_selector("[data-slot=check-status][data-state=bad]", timeout=10_000)
    page.locator("[data-slot=problems] li button").first.click()
    page.wait_for_timeout(250)


def _dry_run(page: Any) -> None:
    page.get_by_role("button", name="Run the dry run").click()
    page.wait_for_selector("[data-slot=dry-run][data-status=done]", timeout=30_000)
    page.wait_for_timeout(250)


def _publish_dialog(page: Any) -> None:
    page.locator("[data-slot=gate]").get_by_role("button", name="Run the dry run").click()
    page.wait_for_selector("[data-slot=gate][data-ready=true]", timeout=30_000)
    page.get_by_role("button", name="Publish v3…").click()
    page.locator("#publish-typed").fill("v3")
    page.wait_for_timeout(300)


def _as_analyst(page: Any) -> None:
    page.evaluate("() => window.__docket.signInAs({ name: 'ana', roles: ['analyst'] })")
    page.wait_for_selector("[data-slot=policy-admin-note]")
    settle(page)


SCREENS: list[Screen] = [
    Screen("queue", "#/queue", "Triage queue, needs review first, fourth row selected", action=_queue_select, tags={"core"}),
    Screen("queue-violating", "#/queue?label=VIOLATING", "VIOLATING labels, newest first; the flagged posting carries the Injection pill",
           full_page=True),
    Screen("queue-section", "#/queue?section=%C2%A75&review_first=0&sort=confidence_asc",
           "Filtered to §5, lowest confidence first"),
    Screen("queue-facet", "#/queue", "The section filter open, with counts under the other filters", action=_section_facet),
    Screen("queue-confirm", "#/queue", "Quick confirm of an ALLOWED label: the row is pending, the toast offers Undo (u)",
           action=_quick_confirm, tags={"core"}),
    Screen("queue-empty", "#/queue?q=zzzz-no-such-posting", "No posting matches: the empty state offers to clear the filters"),
    Screen("health", "#/health", "Pipeline health: decisions, work waiting, cost and latency, workers", tags={"core"}),
    Screen("shortcuts", "#/queue", "Keyboard sheet", action=_press("?")),
    Screen("palette", "#/queue", "Command palette (Ctrl+K)", action=_press("Control+k")),
    Screen("act-as", "#/queue", "Act as: the name reviews are recorded under", action=_act_as),
    Screen("case-violating", "#/case/4146", "VIOLATING decision with evidence in place", live="#/case/{evidence}"),
    Screen("case-long", "#/case/17571", "A long posting with quotes under several sections and tier-0 hints", live="#/case/{evidence}"),
    Screen("case-injection", "#/case/rt-0007", "Posting with an injection attempt", live="#/case/{injection}"),
    Screen("case-review", "#/case/1701?review=ALLOWED", "Review form opened to overturn", live="#/case/{review}?review=ALLOWED"),
    Screen("case-step", "#/case/17571", "n twice: the second quote in reading order, outlined in both panes", action=_case_step,
           live="#/case/{evidence}"),
    Screen("case-hover", "#/case/17571", "Pointer on a highlight: its section's text from the label's policy version",
           action=_case_hover, live="#/case/{evidence}"),
    Screen("case-route", "#/case/17571", "Route tab: each tier's outcome, cost and latency; policy and engine versions",
           action=_tab("Route"), live="#/case/{evidence}"),
    Screen("case-history", "#/case/17688", "History tab: an analyst's review and the labels across policy versions (v1 to v2)",
           action=_tab("History"), live="#/case/{history}"),
    Screen("case-refusal", "#/case/1701?review=ALLOWED", "Overturn submitted without a note: the form says what is missing",
           action=_case_refusal, live="#/case/{review}?review=ALLOWED"),
    Screen("policies", "#/policies", "Versions with author, dates and content hash; the paused re-label above them",
           tags={"policy"}),
    Screen("policy-text", "#/policies/v2/text", "Rendered text of the active policy, with section gutters",
           live="#/policies/{active}/text", tags={"policy"}),
    Screen("policy-edit", "#/policies/v3/edit", "Draft editor", live="#/policies/{draft}/edit", tags={"policy"}),
    Screen("policy-edit-error", "#/policies/v3/edit", "Draft editor with two problems, each on its line",
           action=_policy_error, live="#/policies/{draft}/edit", tags={"policy"}),
    Screen("policy-diff", "#/policies/v3/diff", "Diff of the draft against its parent", live="#/policies/{draft}/diff",
           tags={"policy"}),
    Screen("policy-dryrun", "#/policies/v3/dryrun", "A finished dry run: label moves, quality, shifts by section, changed postings",
           action=_dry_run, full_page=True, live=None, tags={"policy"}),
    Screen("policy-publish", "#/policies/v3/publish", "Publish: the gate's one rule (not met yet) and what publishing does",
           live="#/policies/{draft}/publish", full_page=True, tags={"policy"}),
    Screen("policy-publish-dialog", "#/policies/v3/publish", "The gate met, the version typed in the publish dialog",
           action=_publish_dialog, live=None, tags={"policy"}),
    Screen("policy-relabel", "#/policies/v2/relabel", "The paused re-label: item errors against the breaker, Resume and Abort",
           live="#/policies/{active}/relabel", tags={"policy"}),
    Screen("policies-analyst", "#/policies", "An analyst without policy_admin: the versions and the paused re-label, read only",
           action=_as_analyst, live=None, tags={"policy", "analyst"}),
    Screen("policy-edit-analyst", "#/policies/v3/edit", "An analyst reads the draft's YAML: read only, no checks, no save",
           action=_as_analyst, live=None, tags={"policy", "analyst"}),
    Screen("policy-relabel-analyst", "#/policies/v2/relabel", "An analyst follows the paused re-label: no Resume, Abort or start",
           action=_as_analyst, live=None, tags={"policy", "analyst"}),
]


def live_targets(base_url: str) -> dict[str, str]:
    import httpx

    get = lambda path, **q: httpx.get(base_url + path, params=q, timeout=30).json()
    out: dict[str, str] = {}
    policies = get("v1/policies")
    out["active"] = next((p["version"] for p in policies if p["status"] == "published"), "")
    drafts = [p["version"] for p in policies if p["status"] == "draft"]
    out["draft"] = drafts[-1] if drafts else ""
    for item in get("v1/labels", label="VIOLATING", limit=50)["items"]:
        if (get(f"v1/postings/{item['job_id']}").get("result") or {}).get("evidence_spans"):
            out["evidence"] = item["job_id"]
            break
    review = get("v1/labels", label="NEEDS_REVIEW", limit=1)["items"]
    out["review"] = review[0]["job_id"] if review else ""
    for item in get("v1/labels", limit=50)["items"]:
        if len(get(f"v1/postings/{item['job_id']}").get("history") or []) > 1:
            out["history"] = item["job_id"]
            break
    flagged = [item["job_id"] for item in get("v1/labels", sort="review_first", limit=200)["items"] if item.get("injection")]
    out["injection"] = flagged[0] if flagged else ""
    return out


def shoot(base_url: str, out: Path, screens: list[Screen], viewports: list[str], themes: list[str], *,
          mock: bool) -> tuple[int, int]:
    out.mkdir(parents=True, exist_ok=True)
    problems = 0
    taken = 0
    try:
        targets = {} if mock else {k: v for k, v in live_targets(base_url).items() if v}
    except Exception as e:  # noqa: BLE001
        print(f"live targets unavailable: {e}")
        targets = {}
    if not mock:
        print("live targets:", ", ".join(f"{k}={v}" for k, v in targets.items()) or "(none)")
    with browser() as b:
        for theme in themes:
            for vp in viewports:
                width, height = VIEWPORTS[vp]
                for screen in screens:
                    if mock and not screen.mock:
                        continue
                    target_hash = screen.hash if mock or screen.live == "" else screen.live
                    if target_hash is not None and "{" in target_hash:
                        try:
                            target_hash = target_hash.format(**targets)
                        except KeyError:
                            target_hash = None
                    if target_hash is None:
                        if vp == viewports[0] and theme == themes[0]:
                            print(f"skip   {screen.name}  (needs data this API does not have)")
                        continue
                    ctx = b.new_context(viewport={"width": width, "height": height}, device_scale_factor=1, color_scheme=theme)
                    ctx.add_init_script(f"localStorage.setItem('docket.theme', {json.dumps(theme)})")
                    page = ctx.new_page()
                    issues: list[str] = []
                    page.on("console", lambda m, issues=issues: issues.append(f"console {m.type}: {m.text}")
                            if m.type in ("error", "warning") else None)
                    page.on("pageerror", lambda e, issues=issues: issues.append(f"page error: {e}"))
                    page.on("requestfailed", lambda r, issues=issues: issues.append(f"request failed: {r.url}"))
                    url = f"{base_url}{'?mock=1' if mock else ''}{target_hash}"
                    name = f"{screen.name}-{theme}-{vp}"
                    try:
                        page.goto(url)
                        settle(page)
                        if screen.action:
                            screen.action(page)
                        page.screenshot(path=str(out / f"{name}.png"), full_page=screen.full_page)
                        taken += 1
                        status = "ok"
                    except Exception as e:  # noqa: BLE001
                        issues.append(f"failed: {e}")
                        status = "FAILED"
                    issues = [i for i in issues if "healthz" not in i and not any(x in i for x in screen.expect)]
                    problems += bool(issues)
                    print(f"{status:6} {name}  {screen.note}")
                    for i in issues:
                        print(f"         {i}")
                    ctx.close()
    return taken, problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, help="folder for the PNGs")
    ap.add_argument("--url", help="base URL of a running API; default: serve the static app (mock mode)")
    ap.add_argument("--only", help="comma-separated screen names, or 'core'")
    ap.add_argument("--viewport", default="1440,1280", help="comma-separated: 1440, 1280")
    ap.add_argument("--theme", default="light,dark", help="comma-separated: light, dark")
    ap.add_argument("--list", action="store_true", help="list the screens and exit")
    args = ap.parse_args(argv)
    if args.list:
        for s in SCREENS:
            print(f"{s.name:20} {s.hash:55} {s.note}{'' if s.default else '  (only with --only)'}")
        return 0
    if not args.out:
        ap.error("--out is required")
    screens = [s for s in SCREENS if s.default]
    if args.only:
        wanted = set(args.only.split(","))
        screens = [s for s in SCREENS if s.name in wanted or (wanted & s.tags)]
    viewports = [v for v in args.viewport.split(",") if v in VIEWPORTS]
    themes = [t for t in args.theme.split(",") if t in ("light", "dark")]
    out = args.out if args.out.is_absolute() else REPO_ROOT / args.out
    if args.url:
        base = args.url if args.url.endswith("/") else args.url + "/"
        taken, problems = shoot(base, out, screens, viewports, themes, mock=False)
    else:
        with serve_static(mock_dir=CURATED_DIR) as base:
            taken, problems = shoot(base, out, screens, viewports, themes, mock=True)
    print(f"{taken} screenshots in {out.relative_to(REPO_ROOT)}; screens with problems: {problems}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
