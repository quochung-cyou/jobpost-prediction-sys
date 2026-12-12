from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest

from tests.ui.shoot import CHROMIUM_ARGS, CURATED_DIR, serve_static, settle

LIVE_URL = os.environ.get("DOCKET_UI_URL", "").strip()


def pytest_configure(config: Any) -> None:
    config.addinivalue_line("markers", "curated: run on the curated test fixtures (tests/ui/fixtures/curated), not the demo's recorded data")


@pytest.fixture(scope="module")
def demo_url() -> Iterator[str]:
    with serve_static() as url:
        yield url + "?mock=1"


@pytest.fixture(scope="module")
def curated_url() -> Iterator[str]:
    with serve_static(mock_dir=CURATED_DIR) as url:
        yield url + "?mock=1"


@pytest.fixture()
def base_url(request: Any) -> str:
    if LIVE_URL:
        return LIVE_URL if LIVE_URL.endswith("/") else LIVE_URL + "/"
    return request.getfixturevalue("curated_url" if request.node.get_closest_marker("curated") else "demo_url")


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(args=CHROMIUM_ARGS)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"Chromium for Playwright is not installed: {e}")
        yield b
        b.close()


@pytest.fixture()
def page(browser: Any, base_url: str) -> Iterator[Any]:
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto_hash = lambda h: (pg.goto(base_url + h), settle(pg))  # type: ignore[attr-defined]
    yield pg
    ctx.close()
    assert not errors, f"uncaught errors in the page: {errors}"
