from __future__ import annotations

from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from tests.ui.conftest import LIVE_URL

pytestmark = [pytest.mark.curated, pytest.mark.skipif(bool(LIVE_URL), reason="curated fixtures only: re-label #42")]

STATUS_JS = "(s) => document.querySelector(\"[data-relabel='42'] [data-slot=job-status]\")?.textContent === s"


def card(page: Any, relabel_id: int = 42) -> Any:
    return page.locator(f"[data-relabel='{relabel_id}']")


def test_a_paused_relabel_says_why_and_resumes(page: Any) -> None:
    page.goto_hash("#/policies")
    c = card(page)
    c.wait_for()
    text = c.inner_text()
    assert "paused" in text
    assert "item errors 6 of 10" in text and "the breaker allows 1" in text
    c.get_by_role("button", name="Resume").click()
    page.wait_for_function(STATUS_JS, arg="running")
    assert card(page).get_by_role("button", name="Resume").count() == 0
    assert "resumed by offline" in card(page).inner_text()


def test_a_paused_relabel_can_be_aborted(page: Any) -> None:
    page.goto_hash("#/policies/v2/relabel")
    c = card(page)
    c.wait_for()
    c.get_by_role("button", name="Abort…").click()
    dialog = page.get_by_role("dialog")
    assert "Abort re-label #42?" in dialog.inner_text()
    dialog.get_by_role("button", name="Abort the re-label").click()
    dialog.wait_for(state="hidden")
    page.wait_for_function(STATUS_JS, arg="aborted")
    assert "aborted by offline" in card(page).inner_text()
    assert card(page).get_by_role("button", name="Resume").count() == 0
    refusal = page.evaluate(
        "async () => { const d = window.__docket; try { await d.api.resumeRelabel(42); return null } catch (e) { return d.conflictText(e) } }"
    )
    assert refusal and "aborted" in refusal
