from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from tests.ui.conftest import LIVE_URL
from tests.ui.shoot import settle
from tests.ui.test_smoke import FLAGGED_QUEUE, KEY, POSTING_JS, ROWS_JS, first_unreviewed

FIELD_ORDER = ["title", "location", "department", "salary_range", "employment_type", "required_experience",
               "required_education", "industry", "function", "telecommuting", "has_company_logo", "has_questions",
               "company_profile", "description", "requirements", "benefits"]
ACTIVE_JS = "() => [...document.querySelectorAll('mark[data-slot=ev][data-active]')].map(m => m.dataset.ev.split(' '))"
FIELDS_JS = """() => [...document.querySelectorAll('[data-screen=case] [data-field]')].map(el => {
  const c = el.cloneNode(true);
  c.querySelectorAll('[data-slot=ev-tag], [data-slot=hint-tag]').forEach(t => t.remove());
  return [el.dataset.field, c.textContent];
})"""


def spans(detail: dict) -> list[dict]:
    return (detail.get("result") or {}).get("evidence_spans") or []


def drawn(detail: dict) -> list[int]:
    out = []
    for i, s in enumerate(spans(detail)):
        text = detail["posting"].get(s.get("field"))
        if isinstance(text, str) and s.get("field") in FIELD_ORDER and 0 <= s["start"] < s["end"] <= len(text) \
                and text[s["start"]:s["end"]] == s["quote"]:
            out.append(i)
    return sorted(out, key=lambda i: (FIELD_ORDER.index(spans(detail)[i]["field"]), spans(detail)[i]["start"], i))


def drawn_hints(detail: dict) -> list[dict]:
    out = []
    for s in (detail.get("result") or {}).get("signals") or []:
        text = detail["posting"].get(s.get("field"))
        if s.get("kind") == "pattern" and isinstance(text, str) and s.get("start", -1) >= 0 \
                and text[s["start"]:s["end"]] == s.get("detail"):
            out.append(s)
    return out


def find_case(page: Any, want: Callable[[dict], bool], query: str = "label=VIOLATING&review_first=0", n: int = 50) -> tuple[str, dict]:
    page.goto_hash(f"#/queue?{query}")
    for job_id in page.eval_on_selector_all("tr[data-id]", f"rs => rs.slice(0, {n}).map(r => r.dataset.id)"):
        detail = page.evaluate(POSTING_JS, job_id)
        if want(detail):
            return job_id, detail
    assert LIVE_URL, f"the bundled data has a case for this test on the first {n} rows of #/queue?{query}"
    pytest.skip(f"no case on the first {n} rows of #/queue?{query} has what this test needs")


def open_case(page: Any, job_id: str, query: str = "") -> None:
    page.goto_hash(f"#/case/{job_id}{query}")
    page.wait_for_selector(f"[data-screen=case][data-job='{job_id}']")
    settle(page)


def wait_hash(page: Any, hash_: str) -> None:
    page.wait_for_function("(h) => location.hash === h", arg=hash_)


def review_of(page: Any, job_id: str) -> Any:
    return page.evaluate(POSTING_JS, job_id)["review"]


def wait_review(page: Any, job_id: str, timeout_ms: int = 10_000) -> dict:
    for _ in range(timeout_ms // 250):
        review = review_of(page, job_id)
        if review is not None:
            return review
        page.wait_for_timeout(250)
    pytest.fail(f"no review recorded for job {job_id} within {timeout_ms} ms")


def test_each_field_shows_the_posting_text_as_is(page: Any) -> None:
    page.goto_hash("#/queue?review_first=0")
    ids = page.eval_on_selector_all("tr[data-id]", "rs => rs.slice(0, 12).map(r => r.dataset.id)")
    entities = 0
    for job_id in ids:
        open_case(page, job_id)
        posting = page.evaluate(POSTING_JS, job_id)["posting"]
        shown = page.evaluate(FIELDS_JS)
        assert shown, job_id
        for field, text in shown:
            assert text == posting[field], (job_id, field)
            entities += bool(re.search(r"&[a-z]+;|&#\d+;", text))
    if not LIVE_URL:
        assert entities, "the bundled data has postings with HTML entities"


@pytest.mark.curated
def test_a_quote_that_differs_from_its_offsets_is_listed_not_drawn(page: Any) -> None:
    if LIVE_URL:
        pytest.skip("rewrites the curated fixtures in flight")

    def rewrite(route: Any) -> None:
        response = route.fetch()
        data = response.json()
        s = data["4146"]["result"]["evidence_spans"]
        s[0]["start"] += 1
        s[0]["end"] += 1
        s[1]["start"], s[1]["end"] = 100_000, 100_040
        route.fulfill(response=response, json=data)

    page.route("**/mock/postings.json", rewrite)
    open_case(page, "4146")
    marks = page.eval_on_selector_all("mark[data-slot=ev]", "ms => ms.flatMap(m => m.dataset.ev.split(' '))")
    assert marks and "0" not in marks and "1" not in marks, "never guessed elsewhere in the text"
    notice = page.locator("[data-notice=mismatch]")
    assert sorted(notice.locator("[data-mismatch]").evaluate_all("ls => ls.map(l => l.dataset.mismatch)")) == ["0", "1"]
    assert "The text there reads" in notice.locator("[data-mismatch='0']").inner_text()
    assert "The text there reads" not in notice.locator("[data-mismatch='1']").inner_text()
    assert page.locator("[data-quote='0']").get_attribute("data-placed") == "false"
    left = len(set(marks))
    assert page.locator("[data-slot=quote-position]").inner_text() == f"{left} quote{'' if left == 1 else 's'}"


def test_the_head_and_the_form_stay_in_view_while_the_posting_scrolls(page: Any) -> None:
    job_id, _ = find_case(page, lambda d: len(d["posting"].get("description") or "") > 1200, query="review_first=0")
    open_case(page, job_id)
    pane = page.locator("[data-slot=posting-pane]")
    assert pane.evaluate("p => p.scrollHeight > p.clientHeight + 200"), "a long posting scrolls inside its pane"
    pane.evaluate("p => { p.scrollTop = p.scrollHeight }")
    page.wait_for_timeout(150)
    height = page.viewport_size["height"]
    for what in ("h1", "[data-slot=case-verdict]", "form[data-form=review] button[type=submit]", "[data-slot=quote-position]"):
        box = page.locator(what).first.bounding_box()
        assert box and box["y"] >= 0 and box["y"] + box["height"] <= height, what
    assert page.evaluate("() => window.scrollY") == 0, "the page itself does not scroll"


def test_n_steps_through_the_quotes_in_reading_order(page: Any) -> None:
    job_id, detail = find_case(page, lambda d: len(drawn(d)) >= 2)
    order = drawn(detail)
    open_case(page, job_id)
    position = page.locator("[data-slot=quote-position]")
    assert position.inner_text() == f"{len(order)} quotes"

    def at(k: int) -> None:
        idx = str(order[k])
        assert position.inner_text() == f"Quote {k + 1} of {len(order)}"
        active = page.evaluate(ACTIVE_JS)
        assert active and all(idx in ev for ev in active), (k, active)
        assert page.locator(f"mark[data-slot=ev][data-ev~='{idx}']:not([data-active])").count() == 0
        assert page.locator(f"[data-quote='{idx}']").get_attribute("data-active") == "true"

    page.keyboard.press("n")
    at(0)
    page.keyboard.press("n")
    at(1)
    page.keyboard.press("N")
    at(0)
    page.keyboard.press("N")
    at(len(order) - 1)


def test_h_shows_and_hides_the_hints(page: Any) -> None:
    job_id, _ = find_case(page, lambda d: bool(drawn_hints(d)), query="review_first=0")
    open_case(page, job_id)
    article = page.get_by_role("article", name="Posting")
    switch = page.get_by_role("switch", name=re.compile("Tier-0 hints"))
    assert article.get_attribute("data-hints") == "shown" and switch.get_attribute("aria-checked") == "true"
    assert page.locator("[data-slot=hint]").count() > 0
    page.keyboard.press("h")
    assert article.get_attribute("data-hints") == "hidden" and switch.get_attribute("aria-checked") == "false"
    assert page.locator("[data-slot=hint], [data-slot=hint-tag]").count() == 0
    page.keyboard.press("h")
    assert page.locator("[data-slot=hint]").count() > 0


def test_hovering_a_highlight_shows_its_section_text(page: Any) -> None:
    def has_section(d: dict) -> bool:
        return any(spans(d)[i].get("section") for i in drawn(d))

    job_id, detail = find_case(page, has_section)
    idx = next(i for i in drawn(detail) if spans(detail)[i].get("section"))
    section = spans(detail)[idx]["section"]
    open_case(page, job_id)
    page.locator(f"[data-slot=posting-pane] mark[data-slot=ev][data-ev~='{idx}']").first.hover()
    card = page.locator("[data-slot=section-card]")
    card.wait_for()
    policy = page.evaluate("async (v) => window.__docket.api.policy(v)", detail["result"]["policy_version"])
    text = next(s for s in policy["sections"] if s["id"] == section)
    shown = card.inner_text()
    assert section in shown and text["title"] in shown and text["text"][:60] in shown
    assert detail["result"]["policy_version"] in shown, "the text is the label's own policy version"
    page.mouse.move(2, 2)
    card.wait_for(state="detached")


def test_the_inspector_and_the_posting_point_at_each_other(page: Any) -> None:
    job_id, detail = find_case(page, lambda d: len(drawn(d)) >= 2)
    first, second = drawn(detail)[:2]
    open_case(page, job_id)
    page.locator(f"[data-quote='{second}'] button").click()
    active = page.evaluate(ACTIVE_JS)
    assert active and all(str(second) in ev for ev in active)
    alone = page.locator(f"[data-slot=posting-pane] mark[data-slot=ev][data-ev='{first}']")
    if alone.count() == 0:
        assert LIVE_URL, "the bundled case has a quote drawn on its own"
        pytest.skip("the first quote overlaps another everywhere")
    alone.first.click()
    assert page.locator(f"[data-quote='{first}']").get_attribute("data-active") == "true"
    assert page.get_by_role("tab", name="Label").get_attribute("aria-selected") == "true"


def test_injection_notice_comes_first_and_lists_every_flag(page: Any) -> None:
    page.goto_hash(FLAGGED_QUEUE)
    flagged = [r["job_id"] for r in page.evaluate(ROWS_JS) if r["injection"]]
    if not flagged:
        assert LIVE_URL, "the bundled data has a posting flagged for injection on this page"
        pytest.skip("no posting flagged for injection on the first page of this queue")
    flags = page.evaluate(POSTING_JS, flagged[0])["result"]["injection_flags"]
    open_case(page, flagged[0])
    panel = page.get_by_role("tabpanel")
    assert panel.locator("section").first.get_attribute("data-notice") == "injection"
    assert page.locator("[data-notice=injection] [data-slot=injection-flags] li").count() == len(flags)
    assert page.locator("[data-slot=case-verdict] [data-marker=injection]").count() == 1


@pytest.mark.curated
def test_route_and_history_tabs(page: Any) -> None:
    job_id, detail = find_case(page, lambda d: len(d.get("history") or []) >= 2 and bool(d.get("reviews")), query="review_first=0")
    open_case(page, job_id)
    result = detail["result"]
    page.get_by_role("tab", name="Route").click()
    steps = page.locator("ol[data-slot=route] li[data-step]")
    assert steps.count() == len(result.get("route_steps") or result.get("route") or [])
    assert page.locator("ol[data-slot=route] li[data-decided]").count() == 1
    panel = page.get_by_role("tabpanel").inner_text()
    assert result["policy_version"] in panel and result["engine_hash"][:8] in panel
    page.get_by_role("tab", name=re.compile("^History")).click()
    assert page.locator("li[data-review]").count() == len(detail["reviews"])
    assert page.locator("li[data-label-id]").count() == len(detail["history"])


def test_j_and_k_move_through_the_queue_and_escape_returns(page: Any) -> None:
    page.goto_hash("#/queue")
    ids = page.eval_on_selector_all("tr[data-id]", "rs => rs.slice(0, 2).map(r => r.dataset.id)")
    page.keyboard.press("Enter")
    wait_hash(page, f"#/case/{ids[0]}")
    settle(page)
    position = page.locator("[data-slot=case-position]")
    assert position.inner_text().startswith("1 of ")
    page.keyboard.press("j")
    wait_hash(page, f"#/case/{ids[1]}")
    settle(page)
    assert position.inner_text().startswith("2 of ")
    page.keyboard.press("k")
    wait_hash(page, f"#/case/{ids[0]}")
    settle(page)
    page.keyboard.press("j")
    wait_hash(page, f"#/case/{ids[1]}")
    settle(page)
    page.keyboard.press("Escape")
    page.wait_for_function("() => location.hash.startsWith('#/queue')")
    settle(page)
    assert page.locator("tr[data-id][aria-selected=true]").get_attribute("data-id") == ids[1], "the queue selects the last case"


def test_quick_confirm_on_the_case_can_be_undone(page: Any) -> None:
    page.goto_hash("#/queue")
    index, row = first_unreviewed(page)
    after = page.evaluate("(i) => window.__docket.state.queue.rows[i + 1]?.job_id ?? null", index)
    open_case(page, row["job_id"])
    page.keyboard.press(KEY[row["label"]])
    if after:
        wait_hash(page, f"#/case/{after}")
    assert "undo" in page.locator("[data-sonner-toast]").inner_text().lower()
    page.keyboard.press("u")
    page.wait_for_timeout(4500)
    assert review_of(page, row["job_id"]) is None


def test_quick_confirm_on_the_case_is_recorded_when_the_window_closes(page: Any) -> None:
    page.goto_hash("#/queue")
    _index, row = first_unreviewed(page)
    detail = page.evaluate(POSTING_JS, row["job_id"])
    open_case(page, row["job_id"])
    page.keyboard.press(KEY[row["label"]])
    review = wait_review(page, row["job_id"])
    assert review["outcome"] == "confirmed" and review["decision"] == row["label"]
    assert review["label_id"] == detail["result"]["label_id"]


def test_overturn_to_violating_needs_a_section(page: Any) -> None:
    page.goto_hash("#/queue?label=ALLOWED")
    _index, row = first_unreviewed(page)
    job_id = row["job_id"]
    open_case(page, job_id, "?review=VIOLATING")
    form = page.locator("form[data-form=review]")
    assert form.get_attribute("data-mode") == "overturn"
    form.get_by_label("Note").fill("Asks for a starter-kit payment before the interview.")
    for box in form.get_by_role("checkbox", checked=True).all():
        box.click()
    form.locator("button[type=submit]").click()
    assert "section" in form.get_by_role("alert").inner_text().lower()
    assert review_of(page, job_id) is None
    form.get_by_role("checkbox", name=re.compile(r"^§1 ")).click()
    form.locator("button[type=submit]").click()
    page.wait_for_function(f"() => location.hash !== '#/case/{job_id}?review=VIOLATING'")
    review = review_of(page, job_id)
    assert review["outcome"] == "overturned" and review["decision"] == "VIOLATING" and review["sections"] == ["§1"]


def test_a_number_key_opens_the_overturn_and_ctrl_enter_submits(page: Any) -> None:
    page.goto_hash("#/queue?label=NEEDS_REVIEW")
    _index, row = first_unreviewed(page)
    job_id = row["job_id"]
    open_case(page, job_id)
    form = page.locator("form[data-form=review]")
    assert form.get_attribute("data-mode") == "confirm"
    page.keyboard.press(KEY["ALLOWED"])
    page.wait_for_function("() => document.activeElement?.id === 'review-note'")
    assert form.get_attribute("data-mode") == "overturn"
    assert "Allowed" in form.locator("button[type=submit]").inner_text()
    page.keyboard.press("Control+Enter")
    assert "reason" in form.get_by_role("alert").inner_text().lower()
    note = "Pay is discussed, not charged: the hint does not hold."
    page.keyboard.type(note)
    assert form.get_by_role("alert").count() == 0, "typing clears the refusal"
    page.keyboard.press("Control+Enter")
    page.wait_for_function(f"() => location.hash !== '#/case/{job_id}'")
    review = review_of(page, job_id)
    assert review["outcome"] == "overturned" and review["decision"] == "ALLOWED" and review["note"] == note


def test_r_focuses_the_note_and_escape_leaves_it(page: Any) -> None:
    job_id, _ = find_case(page, lambda d: d.get("result") is not None, query="review_first=0")
    open_case(page, job_id)
    page.keyboard.press("r")
    page.wait_for_function("() => document.activeElement?.id === 'review-note'")
    page.keyboard.type("h n j")
    assert page.locator("#review-note").input_value() == "h n j"
    assert page.evaluate("() => location.hash") == f"#/case/{job_id}"
    page.keyboard.press("Escape")
    assert page.evaluate("() => document.activeElement?.id") != "review-note"
    assert page.evaluate("() => location.hash") == f"#/case/{job_id}"
    page.keyboard.press("Escape")
    page.wait_for_function("() => location.hash.startsWith('#/queue')")


def test_the_keyboard_sheet_lists_the_case_keys(page: Any) -> None:
    job_id, _ = find_case(page, lambda d: d.get("result") is not None, query="review_first=0")
    open_case(page, job_id)
    page.keyboard.press("?")
    sheet = page.get_by_role("dialog")
    sheet.wait_for()
    text = sheet.inner_text()
    for line in ("Next, previous case in the queue", "Next, previous evidence quote", "Show or hide tier-0 hints",
                 "Write a review note", "Submit the review", "Back to the queue"):
        assert line in text


def test_an_unknown_case_says_so(page: Any) -> None:
    page.goto_hash("#/case/no-such-posting-0")
    screen = page.locator("[data-screen=case]")
    assert "No posting #no-such-posting-0" in screen.inner_text()
    screen.get_by_role("link", name="Back to the queue").click()
    page.wait_for_function("() => location.hash.startsWith('#/queue')")
