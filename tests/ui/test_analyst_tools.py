from __future__ import annotations

from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from tests.ui.conftest import LIVE_URL
from tests.ui.shoot import settle
from tests.ui.test_smoke import rows

API = "const { api } = window.__docket;"


def js(page: Any, body: str, arg: Any = None) -> Any:
    return page.evaluate(f"async (arg) => {{ {body} }}", arg)


def facet_menu(page: Any, facet: str) -> Any:
    page.locator(f"[data-facet={facet}]").click()
    menu = page.locator(f"[data-facet-menu={facet}]")
    menu.locator("[data-option]").first.wait_for()
    return menu


def shown_counts(menu: Any) -> dict[str, str]:
    return dict(menu.evaluate(
        "m => [...m.querySelectorAll('[data-option]')].map(o => [o.dataset.option, o.querySelector('[data-slot=facet-count]')?.textContent || ''])"))


def test_filter_controls_follow_the_grammar(page: Any) -> None:
    page.goto_hash("#/queue?review_first=0")
    facets = js(page, API + "return api.facets({ facets: 'label,section' });")["facets"]
    menu = facet_menu(page, "label")
    shown = shown_counts(menu)
    assert all(shown[k] == f"{v:,}" for k, v in facets["label"].items()), (shown, facets["label"])
    menu.locator("[data-option=VIOLATING]").click()
    page.wait_for_function("() => location.hash.includes('label=VIOLATING')")
    settle(page)
    labels = page.evaluate("() => window.__docket.state.queue.rows.map((r) => r.label)")
    assert labels and set(labels) == {"VIOLATING"}
    under = js(page, API + "return api.facets({ label: 'VIOLATING', facets: 'section' });")["facets"]["section"]
    menu = facet_menu(page, "section")
    shown = shown_counts(menu)
    assert all(shown[k] == f"{v:,}" for k, v in under.items()), (shown, under)
    page.keyboard.press("Escape")
    two = sorted(facets["section"], key=lambda s: -facets["section"][s])[:2]
    if len(two) == 2:
        page.goto_hash(f"#/queue?review_first=0&section={','.join(two)}&section_match=all")
        cited = page.evaluate("() => window.__docket.state.queue.rows.map((r) => r.policy_sections)")
        assert all(set(two) <= set(c) for c in cited)
        menu = facet_menu(page, "section")
        assert menu.locator("[data-slot=section-match] [aria-checked=true], [data-slot=section-match] [data-state=on]").inner_text().strip() == "all"
        page.keyboard.press("Escape")
    page.goto_hash("#/queue?review_first=0&sort=oldest&label=ALLOWED&q=zzzz-no-such-posting")
    assert rows(page).count() == 0 and "No postings match" in page.locator("[data-slot=empty]").inner_text()
    page.get_by_role("button", name="Clear filters").click()
    page.wait_for_function("() => !location.hash.includes('q=') && !location.hash.includes('label=')")
    assert "sort=oldest" in page.evaluate("() => location.hash")
    settle(page)
    assert rows(page).count() > 0


def test_sort_and_paging(page: Any) -> None:
    page.goto_hash("#/queue?review_first=0&sort=confidence_asc")
    conf = page.evaluate("() => window.__docket.state.queue.rows.map((r) => r.confidence)")
    assert conf == sorted(conf)
    assert page.locator("[data-slot=queue-count]").inner_text().strip().endswith("shown")


CONFLICT_JS = """() => {
  const { ApiError, conflictText } = window.__docket;
  const e = (status, code, extra = {}) => conflictText(new ApiError(status, { code, message: `server says ${code}`, ...extra }));
  return {
    label_moved: e(409, 'label_moved', { current_model_label: 'VIOLATING', labeled_at: new Date().toISOString() }),
    content_changed: e(409, 'content_changed'),
    label_stale: e(409, 'label_stale'),
    velocity_limit: e(429, 'velocity_limit', { limit: 'review_max_per_minute', limit_value: 10, retry_after_seconds: 42 }),
    overturn_limit: e(429, 'velocity_limit', { limit: 'overturn_max_per_10min', limit_value: 40, retry_after_seconds: 300 }),
    unknown: e(409, 'something_new'),
  };
}"""


def test_every_conflict_code_has_its_own_sentence(page: Any) -> None:
    page.goto_hash("#/queue")
    t = page.evaluate(CONFLICT_JS)
    assert "Violating" in t["label_moved"] and "reload" in t["label_moved"]
    assert "edited the posting" in t["content_changed"]
    assert "no label yet" in t["label_stale"]
    assert "10 reviews a minute" in t["velocity_limit"] and "42 s" in t["velocity_limit"]
    assert "40 overturns in ten minutes" in t["overturn_limit"] and "5 min" in t["overturn_limit"]
    assert t["unknown"] == "server says something_new"
    assert len(set(t.values())) == len(t)


@pytest.mark.skipif(not LIVE_URL, reason="edits a posting through the marketplace endpoint (live API with auth off)")
def test_content_changed_while_reading_is_explained(page: Any) -> None:
    page.goto_hash("#/queue?label=ALLOWED")
    target = page.evaluate("() => window.__docket.state.queue.rows.find((r) => r.review_status === 'unreviewed')")
    if not target:
        pytest.skip("no unreviewed ALLOWED posting")
    page.goto_hash(f"#/case/{target['job_id']}")
    page.evaluate("""async (id) => {
      const p = (await window.__docket.api.posting(id)).posting;
      const res = await fetch('v1/postings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...p, description: `${p.description} Edited while the analyst read it.` }) });
      if (!res.ok) throw new Error(await res.text());
    }""", target["job_id"])
    form = page.locator("form[data-form=review]")
    form.locator("button[type=submit]").click()
    page.wait_for_selector("form[data-form=review] [data-action=reload-case]")
    assert "edited the posting after you opened it" in form.get_by_role("alert").inner_text()
