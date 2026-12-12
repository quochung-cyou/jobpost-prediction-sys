from __future__ import annotations

import time
from typing import Any

import pytest

from tests.ui.conftest import LIVE_URL
from tests.ui.shoot import settle

POLICY_JS = "async (v) => window.__docket.api.policy(v)"

pytestmark = pytest.mark.skipif(bool(LIVE_URL), reason="edits the bundled draft")


def open_visual(page: Any, version: str = "v2") -> None:
    page.goto_hash(f"#/policies/{version}")
    page.wait_for_selector("[data-editor-mode=visual] [data-slot=visual-editor]")
    settle(page)


def section(page: Any, sid: str) -> None:
    page.locator(f"nav[aria-label=Sections] button[data-section='{sid}']").click()
    page.wait_for_selector(f"text={sid}")


def test_visual_is_the_default_and_reads_the_draft(page: Any) -> None:
    open_visual(page)
    assert page.locator("[data-slot=visual-editor]").get_attribute("data-step") == "sections"
    names = page.locator("nav[aria-label=Sections] button[data-section]").evaluate_all("bs => bs.map((b) => b.dataset.section)")
    assert names == ["§1", "§2", "§3", "§4", "§5", "§6"]
    section(page, "§6")
    assert page.locator("#vs-title-5").input_value() == "Work-from-home task bait"
    assert page.get_by_role("radio", name="Needs review").first.get_attribute("aria-checked") == "true"
    view = page.locator("[data-slot=hint][data-hint-index='0'] [data-slot=regex-view]").inner_text()
    assert "home-based" in view and "data entry" in view and "same sentence" in view
    assert "[^" not in view


def test_a_word_hint_catches_text_and_saves_as_a_pattern(page: Any) -> None:
    open_visual(page)
    section(page, "§1")
    before = page.evaluate(POLICY_JS, "v2")
    n = len(before["sections"][0]["hints"])
    page.get_by_role("button", name="Add hint").click()
    chips = page.locator(f"[data-slot=hint][data-hint-index='{n}'] input[aria-label^='Add to']")
    chips.fill("joining fee")
    chips.press("Enter")
    chips.fill("starter pack")
    chips.press("Enter")
    page.locator("textarea[aria-label='Text to test']").fill("Before you start, pay a Joining Fee of 40 dollars.")
    mark = page.locator(f"[data-slot=section-tester] mark[data-hint='{n}']")
    mark.wait_for()
    assert mark.inner_text().startswith("Joining Fee")
    assert "Joining Fee" in page.locator(f"[data-slot=hint][data-hint-index='{n}'] [data-slot=hint-catches]").inner_text()
    page.wait_for_selector("[data-slot=check-status][data-state=ok]", timeout=5_000)
    page.keyboard.press("Control+s")
    page.wait_for_selector("[data-slot=save-status][data-state=saved]", timeout=10_000)
    after = page.evaluate(POLICY_JS, "v2")
    assert after["sections"][0]["hints"][n] == r"\b(joining\s+fee|starter\s+pack)\b"
    assert after["sections"][0]["hints"][:n] == before["sections"][0]["hints"]
    assert after["yaml"].startswith("# Recruitment fraud policy pack, version 2")
    page.get_by_role("radio", name="YAML").click()
    text = page.locator("textarea[aria-label='Policy YAML']").input_value()
    assert r"'\b(joining\s+fee|starter\s+pack)\b'" in text


def test_saving_without_edits_keeps_the_content_hash(page: Any) -> None:
    open_visual(page)
    before = page.evaluate(POLICY_JS, "v2")
    page.locator("[data-step-key=basics]").click()
    title = page.locator("#vp-title")
    title.fill(before["title"] + " x")
    page.wait_for_selector("[data-slot=save-status][data-state=dirty]")
    title.fill(before["title"])
    page.keyboard.press("Control+s")
    page.wait_for_selector("[data-slot=save-status][data-state=saved]", timeout=10_000)
    after = page.evaluate(POLICY_JS, "v2")
    assert after["content_hash"] == before["content_hash"]


def test_a_broken_pattern_is_reported_on_its_hint(page: Any) -> None:
    open_visual(page)
    section(page, "§3")
    hint = page.locator("[data-slot=hint][data-hint-index='0']")
    hint.get_by_role("button", name="Hint 1 pattern source").click()
    hint.locator("textarea[aria-label='Hint 1 pattern']").fill(r"\b(money mule")
    page.wait_for_selector("[data-slot=check-status][data-state=bad]", timeout=5_000)
    assert hint.get_by_role("alert").count() >= 1
    badge = page.locator("[data-step-key=sections]").inner_text()
    assert any(ch.isdigit() for ch in badge)
    page.keyboard.press("Control+s")
    page.wait_for_selector("[data-slot=save-status][data-state=error]", timeout=5_000)


def test_the_rule_simulator_applies_the_combination_rule(page: Any) -> None:
    open_visual(page)
    page.locator("[data-step-key=decision]").click()
    result = page.locator("[data-slot=rule-result]")
    assert result.get_attribute("data-label") == "ALLOWED"
    page.get_by_label("§5 applies").click()
    assert result.get_attribute("data-label") == "NEEDS_REVIEW"
    page.get_by_label("§6 applies").click()
    assert result.get_attribute("data-label") == "VIOLATING"
    page.get_by_label("§5 applies").click()
    page.get_by_label("§6 applies").click()
    page.get_by_label("§1 applies").click()
    assert result.get_attribute("data-label") == "VIOLATING"


def test_field_check_dropdowns(page: Any) -> None:
    open_visual(page)
    section(page, "§5")
    rows = page.locator("[data-slot=field-check]")
    assert rows.count() == 2
    assert "Company profile" in rows.nth(0).inner_text() and "is empty" in rows.nth(0).inner_text()
    assert "Has a company logo" in rows.nth(1).inner_text() and "is no" in rows.nth(1).inner_text()
    time.sleep(0.2)
