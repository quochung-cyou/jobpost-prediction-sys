from __future__ import annotations

import re
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from tests.ui.conftest import LIVE_URL
from tests.ui.shoot import settle

pytestmark = [pytest.mark.curated,
              pytest.mark.skipif(bool(LIVE_URL), reason="curated fixtures only: signInAs stands in for Keycloak there")]

ANA = {"name": "ana", "roles": ["analyst"]}
PAUL = {"name": "paul", "roles": ["analyst", "policy_admin"]}
EDITOR = "textarea[aria-label='Policy YAML']"
NOTE = "[data-slot=policy-admin-note]"
WRITES = re.compile(r"^(New draft from |Save|Revert|Run the dry run|Start the re-label|Resume|Abort…|Publish )")


def sign_in(page: Any, who: dict | None, hash_: str, ready: str) -> None:
    page.goto_hash("#/queue")
    page.evaluate("(w) => window.__docket.signInAs(w)", who)
    page.evaluate("(h) => { location.hash = h }", hash_)
    page.wait_for_selector(ready)
    settle(page)


def writes(page: Any) -> Any:
    return page.get_by_role("button", name=WRITES)


def test_the_header_names_the_analyst(page: Any) -> None:
    sign_in(page, ANA, "#/policies", "[data-slot=versions]")
    account = page.locator("[data-slot=account]")
    assert account.get_attribute("data-user") == "ana" and account.get_attribute("data-roles") == "analyst"
    assert page.inner_text("[data-slot=account-roles]") == "Analyst"


def test_an_analyst_reads_every_version_and_cannot_draft(page: Any) -> None:
    sign_in(page, ANA, "#/policies", "[data-relabel='42']")
    statuses = page.locator("[data-slot=versions] tr[data-version]").evaluate_all("(rows) => rows.map((r) => r.dataset.status)")
    assert {"draft", "published"} <= set(statuses)
    assert writes(page).count() == 0
    note = page.locator(NOTE).first.inner_text()
    assert "Signed in as ana (Analyst)" in note and "a policy admin drafts, publishes and re-labels" in note
    page.get_by_role("button", name="Actions for v2").click()
    menu = page.get_by_role("menu")
    assert "Open v2" in menu.inner_text() and "New draft" not in menu.inner_text()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Actions for v3").click()
    assert "Read the YAML" in page.get_by_role("menu").inner_text()
    page.keyboard.press("Escape")
    card = page.locator("[data-relabel='42']")
    assert "item errors 6 of 10" in card.inner_text()
    assert card.get_by_role("button").count() == 0
    assert "A policy admin resumes or aborts it." in card.locator(NOTE).inner_text()


def test_an_analyst_reads_a_draft_and_its_finished_dry_run(page: Any) -> None:
    page.goto_hash("#/policies")
    run_id = page.evaluate("async () => (await window.__docket.api.dryRun('v3', { sample: 'dev_val', limit: 200, baseline: 'rerun' })).dry_run_id")
    page.evaluate("(w) => window.__docket.signInAs(w)", ANA)
    page.evaluate("() => { location.hash = '#/policies/v3' }")
    page.wait_for_selector("[data-tab=edit][data-read-only=true]")
    settle(page)
    editable = page.evaluate(
        """() => [...document.querySelectorAll('[data-slot=visual-editor] input, [data-slot=visual-editor] textarea')]
                  .filter((e) => !e.disabled && !e.closest('[data-slot=section-tester]')).length"""
    )
    assert editable == 0
    page.get_by_role("radio", name="YAML").click()
    page.wait_for_selector("[data-editor-mode=yaml] [data-tab=edit][data-read-only=true]")
    head = page.locator("[data-screen=policies] header").first.inner_text()
    assert "Signed in as ana (Analyst)" in head and "a policy admin edits, dry-runs and publishes it" in head
    editor = page.locator(EDITOR)
    before = editor.input_value()
    assert before.strip() and editor.get_attribute("readonly") is not None
    editor.click()
    page.keyboard.type("x: 1")
    page.keyboard.press("Control+s")
    assert editor.input_value() == before
    assert page.locator("[data-slot=read-only]").inner_text().strip() == "Read only"
    assert page.locator("[data-slot=check-status], [data-slot=save-status]").count() == 0
    assert "A policy admin edits and saves v3." in page.locator("[data-tab=edit]").inner_text()
    assert writes(page).count() == 0
    page.get_by_role("tab", name="Rendered").click()
    page.wait_for_selector("[data-tab=text]")
    assert page.locator("[data-tab=text]").inner_text().strip()
    page.get_by_role("tab", name=re.compile(r"Diff$")).click()
    page.wait_for_selector("section[data-tab=diff]")
    settle(page)
    assert "v2" in page.locator("section[data-tab=diff]").get_attribute("aria-label")
    page.get_by_role("tab", name=re.compile(r"Dry run$")).click()
    page.wait_for_selector(f"[data-slot=dry-run][data-status=done] >> text=Dry run #{run_id}", timeout=15_000)
    tab = page.locator("[data-tab=dryrun]")
    assert tab.locator("[data-slot=tile]").count() == 4 and tab.locator("[data-slot=changed]").count() == 1
    assert tab.locator("form").count() == 0 and writes(page).count() == 0
    assert "A policy admin starts the dry runs of v3." in tab.locator(NOTE).inner_text()
    page.get_by_role("tab", name=re.compile(r"Publish$")).click()
    gate = page.locator("[data-gate=publish]")
    gate.wait_for()
    assert "Publishing needs the policy admin role" in gate.inner_text() and "Signed in as ana" in gate.inner_text()


def test_an_analyst_follows_a_relabel_and_cannot_start_one(page: Any) -> None:
    sign_in(page, ANA, "#/policies/v2/relabel", "[data-tab=relabel] [data-relabel='42']")
    tab = page.locator("[data-tab=relabel]")
    text = tab.inner_text()
    assert "paused" in text and "item errors 6 of 10" in text and "the breaker allows 1" in text
    assert tab.locator("form").count() == 0 and writes(page).count() == 0
    assert "A policy admin starts the re-labels under v2." in tab.locator(f":scope > {NOTE}").inner_text()
    assert "a policy admin drafts from it and starts re-labels" in page.locator("[data-screen=policies] header").first.inner_text()


def test_the_sample_data_without_sign_in_offers_every_write(page: Any) -> None:
    page.goto_hash("#/policies")
    page.locator("[data-relabel='42']").wait_for()
    assert page.get_by_role("button", name="New draft from v2").count() == 1
    assert page.locator("[data-relabel='42']").get_by_role("button", name="Resume").count() == 1
    assert page.locator(NOTE).count() == 0
    page.evaluate("(w) => window.__docket.signInAs(w)", ANA)
    page.wait_for_selector(NOTE)
    assert writes(page).count() == 0
    page.evaluate("() => window.__docket.signInAs(null)")
    page.get_by_role("button", name="New draft from v2").wait_for()
    assert page.locator(NOTE).count() == 0
    page.evaluate("(w) => window.__docket.signInAs(w)", PAUL)
    page.wait_for_selector("[data-slot=account][data-user=paul]")
    assert page.get_by_role("button", name="New draft from v2").count() == 1
    assert page.locator("[data-relabel='42']").get_by_role("button", name="Resume").count() == 1
    assert page.locator(NOTE).count() == 0
    page.evaluate("() => { location.hash = '#/policies/v3' }")
    page.wait_for_selector("[data-tab=edit]:not([data-read-only])")
    assert page.locator("[data-slot=account]").get_attribute("data-user") == "paul"
    assert page.get_by_role("button", name=re.compile(r"^Save")).count() == 1
