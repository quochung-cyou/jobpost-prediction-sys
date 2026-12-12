from __future__ import annotations

from typing import Any

from tests.ui.test_case import find_case, open_case


def test_an_escalated_route_tells_how_its_label_was_reached(page: Any) -> None:
    job_id, detail = find_case(
        page,
        lambda d: any(s.get("step") == "tier2" for s in (d.get("result") or {}).get("route_steps") or []),
        query="review_first=0",
        n=80,
    )
    open_case(page, job_id)
    page.get_by_role("tab", name="Route").click()
    story = page.locator("[data-slot=label-story]").inner_text()
    assert "Haiku 5.5 read the posting" in story
    assert "Opus 5.5 re-read it" in story
    assert "Sent to tier 2 because" in story and "Final label:" in story
    tier2 = page.locator("ol[data-slot=route] li[data-step=tier2]").first
    assert "Tier 2 · Opus 5.5" in tier2.inner_text()
    tier2.get_by_text("What is this step?").click()
    info = tier2.locator("[data-slot=step-info]").inner_text()
    assert "up to 4 tool calls" in info and "Only for escalated postings" in info
    steps = detail["result"]["route_steps"]
    assert page.locator("ol[data-slot=route] li[data-step]").count() == len(steps)
    assert page.locator("ol[data-slot=route] li[data-step]").first.inner_text().count("at +") == 1


def test_a_tier1_route_says_no_escalation(page: Any) -> None:
    job_id, _ = find_case(
        page,
        lambda d: [s.get("step") for s in (d.get("result") or {}).get("route_steps") or []] == ["detector", "tier0", "tier1", "reconcile", "decision"],
        query="review_first=0",
        n=80,
    )
    open_case(page, job_id)
    page.get_by_role("tab", name="Route").click()
    story = page.locator("[data-slot=label-story]").inner_text()
    assert "No escalation trigger fired" in story and "Tier 0 only routes" in story
    det = page.locator("ol[data-slot=route] li[data-step=detector]").inner_text()
    assert "Injection check" in det and "rules" in det
