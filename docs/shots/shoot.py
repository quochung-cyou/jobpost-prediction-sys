import argparse
import contextlib
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2]))
from specs import SHOTS  # noqa: E402
from tests.ui.shoot import serve_static  # noqa: E402

OUT = HERE.parent / "figures"
OVERLAY = (HERE / "overlay.js").read_text()


def shoot(page, base, shot):
    page.set_viewport_size({"width": 1440, "height": shot.height})
    page.goto(base.rstrip("/") + "/" + shot.hash)
    page.wait_for_selector(shot.ready)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(1000)
    if shot.tab:
        page.get_by_role("tab", name=shot.tab).click()
        page.wait_for_timeout(800)
    if shot.click:
        page.get_by_text(shot.click, exact=True).first.click()
        page.wait_for_timeout(600)
    page.mouse.move(0, 899)
    missing = page.evaluate(OVERLAY, {"marks": shot.marks, "css": shot.css})
    if missing:
        raise SystemExit(f"{shot.name}: nothing matches {missing}")
    path = OUT / f"shot-{shot.name}.png"
    page.screenshot(path=str(path), clip=shot.clip)
    print(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = set(filter(None, args.only.split(",")))
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-gpu"])
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
        with contextlib.ExitStack() as stack:
            mock = None
            for shot in SHOTS:
                if only and shot.name not in only:
                    continue
                if shot.mock and mock is None:
                    mock = stack.enter_context(serve_static())
                shoot(page, mock if shot.mock else args.url, shot)
        browser.close()


if __name__ == "__main__":
    main()
