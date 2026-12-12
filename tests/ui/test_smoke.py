from __future__ import annotations

import re
import time
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

from tests.ui.conftest import LIVE_URL
from tests.ui.shoot import settle

POSTING_JS = "async (id) => window.__docket.api.posting(id)"
ROWS_JS = "() => window.__docket.state.queue.rows.map((r) => ({ job_id: r.job_id, label: r.label, review_status: r.review_status, injection: r.injection === true }))"
KEY = {"VIOLATING": "1", "ALLOWED": "2", "NEEDS_REVIEW": "3"}
FLAGGED_QUEUE = "#/queue?review_first=0&sort=recently_labeled"

EDITOR = "textarea[aria-label='Policy YAML']"


def rows(page: Any) -> Any:
    return page.locator("tr[data-id]")


def select_row(page: Any, index: int) -> str:
    page.keyboard.press("g")
    for _ in range(index):
        page.keyboard.press("j")
    selected = page.locator("tr[data-id][aria-selected=true]")
    assert selected.count() == 1
    return selected.get_attribute("data-id")


def first_unreviewed(page: Any) -> tuple[int, dict]:
    shown = page.evaluate(ROWS_JS)
    for i, r in enumerate(shown):
        if r["review_status"] == "unreviewed":
            return i, r
    assert LIVE_URL, "the bundled data has an unreviewed posting on the first page"
    pytest.skip("no unreviewed posting on the first page of the queue")


def use_yaml(page: Any) -> None:
    page.wait_for_selector("[data-editor-mode]")
    if page.locator("[data-editor-mode=yaml]").count() == 0:
        page.get_by_role("radio", name="YAML").click()
        page.wait_for_selector("[data-editor-mode=yaml]")


def open_draft(page: Any) -> str:
    page.goto_hash("#/policies")
    drafts = page.locator("[data-slot=versions] tr[data-status=draft]")
    if drafts.count() == 0:
        page.get_by_role("button", name=re.compile(r"^New draft from ")).click()
    else:
        drafts.first.get_by_role("link").first.click()
    use_yaml(page)
    page.wait_for_selector(EDITOR)
    settle(page)
    assert page.get_by_role("tab", name="Edit").get_attribute("aria-selected") == "true"
    return page.locator("[data-screen=policies]").get_attribute("data-version")


def save_status(page: Any) -> Any:
    return page.locator("[data-slot=save-status]")


def test_queue_lists_labeled_postings(page: Any) -> None:
    page.goto_hash("#/queue")
    assert rows(page).count() > 0
    first = rows(page).first
    assert first.locator("[data-slot=verdict]").count() == 1
    assert first.locator("[data-slot=row-title]").inner_text().strip()
    ledger = page.locator("[data-slot=ledger]").inner_text()
    for word in ("Violating", "Allowed", "Needs review", "Queue", "Latency"):
        assert word.lower() in ledger.lower()


LABELED_FITS_JS = """() => {
  const time = document.querySelector('[data-screen="queue"] tr[data-id] td time');
  const td = time.closest('td');
  const probe = time.cloneNode(false);
  probe.textContent = '59 min ago';
  probe.style.position = 'absolute';
  td.appendChild(probe);
  const pad = parseFloat(getComputedStyle(td).paddingLeft) + parseFloat(getComputedStyle(td).paddingRight);
  const out = { text: probe.getBoundingClientRect().width, room: td.getBoundingClientRect().width - pad };
  probe.remove();
  return out;
}"""


@pytest.mark.parametrize("width", [1280, 1440])
def test_queue_labeled_time_fits_its_column(page: Any, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto_hash("#/queue")
    page.wait_for_selector('[data-screen="queue"] tr[data-id] td time')
    fit = page.evaluate(LABELED_FITS_JS)
    assert fit["text"] <= fit["room"] + 0.5, fit


@pytest.mark.parametrize("sort", ["newest", "confidence_asc"])
def test_needs_review_first(page: Any, sort: str) -> None:
    page.goto_hash(f"#/queue?sort={sort}")
    order = page.eval_on_selector_all(
        "tbody tr[data-group], tbody tr[data-id]",
        "trs => trs.map(t => t.dataset.group ? '# ' + t.querySelector('[data-slot=group-title]').textContent"
        " : t.querySelector('[data-slot=verdict]').dataset.label)",
    )
    assert order[0] == "# Needs review"
    rest = order.index("# Violating and allowed") if "# Violating and allowed" in order else len(order)
    assert all(x == "NEEDS_REVIEW" for x in order[1:rest])
    assert "NEEDS_REVIEW" not in order[rest + 1 :]


def test_filter_by_section(page: Any) -> None:
    page.goto_hash("#/queue?review_first=0")
    page.get_by_role("button", name="Section").click()
    menu = page.locator("[data-facet-menu=section]")
    menu.locator("[data-option] [data-slot=facet-count]").first.wait_for()
    section = menu.evaluate(
        """m => [...m.querySelectorAll('[data-option]')]
              .map(o => [o.dataset.option, Number((o.querySelector('[data-slot=facet-count]')?.textContent || '0').replace(/,/g, ''))])
              .sort((a, b) => b[1] - a[1])[0][0]"""
    )
    menu.locator(f"[data-option='{section}']").click()
    page.wait_for_function("() => location.hash.includes('section=')")
    page.keyboard.press("Escape")
    settle(page)
    n = rows(page).count()
    assert n > 0
    cited = page.eval_on_selector_all(
        "tr[data-id]", "rs => rs.map(r => [...r.querySelectorAll('[data-slot=section]')].map(s => s.dataset.section))"
    )
    assert all(section in c for c in cited), (section, cited)
    assert section in page.locator("[data-facet=section]").inner_text()


def test_case_highlights_quote_at_its_offsets(page: Any) -> None:
    page.goto_hash("#/queue?label=VIOLATING&review_first=0")
    ids = page.eval_on_selector_all("tr[data-id]", "rs => rs.slice(0, 12).map(r => r.dataset.id)")
    assert ids
    for job_id in ids:
        page.goto_hash(f"#/case/{job_id}")
        if page.locator("mark[data-slot=ev]").count():
            break
    else:
        pytest.fail(f"no VIOLATING case with highlighted evidence among {ids}")
    detail = page.evaluate(POSTING_JS, job_id)
    spans = detail["result"]["evidence_spans"]
    assert spans
    for idx, span in enumerate(spans):
        text = str(detail["posting"][span["field"]])
        assert "".join(list(text)[span["start"] : span["end"]]) == span["quote"]
        placed = page.evaluate(
            """(idx) => {
              const marks = [...document.querySelectorAll('mark[data-slot=ev]')]
                .filter(m => m.dataset.ev.split(' ').includes(String(idx)));
              return { text: marks.map(m => m.textContent).join(''),
                       fields: [...new Set(marks.map(m => m.closest('[data-field]')?.dataset.field))] };
            }""",
            idx,
        )
        assert placed["text"] == span["quote"], (job_id, idx)
        assert placed["fields"] == [span["field"]], (job_id, idx)
    tags = page.eval_on_selector_all("[data-slot=ev-tag]", "ts => ts.map(t => t.textContent)")
    assert set(tags) <= {s["section"] for s in spans if s.get("section")} | {"ev"}


BREAK_YAML_JS = """() => {
  const ta = document.querySelector('textarea[aria-label="Policy YAML"]');
  ta.value = ta.value.replace(/alone: VIOLATING/, 'alone: MAYBE')
                     .replace(/(hints:[ \\t]*\\n[ \\t]*- '?)/, '$1(unclosed ');
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}"""
SET_YAML_JS = """(text) => {
  const ta = document.querySelector('textarea[aria-label="Policy YAML"]');
  ta.value = text;
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}"""
POLICY_JS = "async (v) => window.__docket.api.policy(v)"
BROKEN = ("MAYBE", "(unclosed")


def problem_lines(page: Any) -> list[int]:
    problems = page.locator("[data-slot=problems]")
    lines = [int(x) for x in re.findall(r"line (\d+)", problems.inner_text())]
    assert lines, "a problem is tied to a line"
    yaml_lines = page.eval_on_selector(EDITOR, "ta => ta.value.split('\\n')")
    for n in lines:
        assert any(w in yaml_lines[n - 1] for w in BROKEN), (n, yaml_lines[n - 1])
    marked = page.eval_on_selector_all("[data-slot=gutter] [data-error]", "gs => gs.map(g => Number(g.dataset.line))")
    assert sorted(set(marked)) == sorted(set(lines))
    inline = page.eval_on_selector_all("[data-slot=line-message]", "ms => ms.map(m => Number(m.parentElement.dataset.line))")
    assert sorted(set(inline)) == sorted(set(lines))
    return lines


def test_policy_draft_validation_error_shown(page: Any) -> None:
    open_draft(page)
    page.evaluate(BREAK_YAML_JS)
    page.get_by_role("button", name="Save").click()
    page.wait_for_selector("[data-slot=save-status][data-state=error]")
    assert "Not saved" in save_status(page).inner_text()
    assert page.locator("[data-slot=problems] li").count() >= 2
    problem_lines(page)
    page.get_by_role("button", name="Revert").click()
    assert page.locator("[data-slot=gutter] [data-error]").count() == 0
    assert page.locator("[data-slot=problems]").count() == 0


def test_policy_draft_checked_as_you_type(page: Any) -> None:
    version = open_draft(page)
    original = page.eval_on_selector(EDITOR, "ta => ta.value")
    page.evaluate(BREAK_YAML_JS)
    page.wait_for_selector("[data-slot=check-status][data-state=pending]", timeout=2_000)
    page.wait_for_selector("[data-slot=check-status][data-state=bad]", timeout=10_000)
    assert "Unsaved changes" in save_status(page).inner_text()
    lines = problem_lines(page)
    yaml_lines = page.eval_on_selector(EDITOR, "ta => ta.value.split('\\n')")
    found = {w for n in lines for w in BROKEN if w in yaml_lines[n - 1]}
    assert found == set(BROKEN), "every problem is reported, not only the first"
    assert "MAYBE" not in page.evaluate(POLICY_JS, version)["yaml"], "checking saves nothing"
    page.evaluate(SET_YAML_JS, original)
    page.wait_for_selector("[data-slot=yaml-editor][data-stale] [data-slot=line-message]", timeout=2_000)
    page.wait_for_selector("[data-slot=check-status][data-state=ok]", timeout=10_000)
    assert page.locator("[data-slot=gutter] [data-error]").count() == 0
    assert page.locator("[data-slot=problems] li").count() == 0
    assert "No changes" in save_status(page).inner_text() or "Last saved" in save_status(page).inner_text()


def test_injection_rows_are_marked(page: Any) -> None:
    page.goto_hash(FLAGGED_QUEUE)
    flagged = [r["job_id"] for r in page.evaluate(ROWS_JS) if r["injection"]]
    if not flagged:
        assert LIVE_URL, "the bundled data has a posting flagged for injection on this page"
        pytest.skip("no posting flagged for injection on the first page of this queue")
    pills = dict(page.eval_on_selector_all(
        "tr[data-id]", "rs => rs.map(r => [r.dataset.id, r.querySelector('[data-marker=injection]')?.textContent || ''])"
    ))
    assert {job_id for job_id, text in pills.items() if text} == set(flagged)
    assert all("Injection" in pills[job_id] for job_id in flagged), "the marker is a word, not a colour"
    assert page.locator(f"tr[data-id='{flagged[0]}'] [data-marker=injection]").get_attribute("title")


def test_injection_case_has_a_notice(page: Any) -> None:
    page.goto_hash(FLAGGED_QUEUE)
    flagged = [r["job_id"] for r in page.evaluate(ROWS_JS) if r["injection"]]
    if not flagged:
        assert LIVE_URL, "the bundled data has a posting flagged for injection on this page"
        pytest.skip("no posting flagged for injection on the first page of this queue")
    page.goto_hash(f"#/case/{flagged[0]}")
    assert page.locator("[data-notice=injection]").count() == 1


PARITY_JS = """async () => {
  const { api, getMode, policy: P, yaml: Y } = window.__docket;
  // Python's own diffs: the API in live mode; in mock mode the file tests/ui/mockdata.py wrote
  const pyDiffs = getMode() === 'mock' ? await (await fetch('mock/policy_diffs.json')).json() : null;
  const out = [];
  for (const s of await api.policies()) {
    const p = await api.policy(s.version);
    const { errors, policy } = P.validate(Y.parse(p.yaml).value);
    out.push({ version: s.version, check: 'render', ok: P.render(p) === p.rendered });
    out.push({ version: s.version, check: 'content_hash', ok: (await P.contentHash(p)) === p.content_hash });
    out.push({ version: s.version, check: 'yaml -> policy', ok: Boolean(policy) && (await P.contentHash(policy)) === p.content_hash,
               detail: errors.map((e) => e.msg) });
    if (!p.parent_version) continue;
    const d = P.diff(await api.policy(p.parent_version), p);
    const want = pyDiffs ? pyDiffs[s.version] : await api.diff(s.version, p.parent_version);
    for (const k of ['added', 'removed', 'changed', 'decision_changed', 'edge_cases_changed'])
      out.push({ version: s.version, check: `diff.${k}`, ok: JSON.stringify(d[k]) === JSON.stringify(want[k]) });
    out.push({ version: s.version, check: 'diff.global_change', ok: P.isGlobalChange(d) === want.global_change });
  }
  return out;
}"""


def test_policy_logic_in_the_browser_matches_python(page: Any) -> None:
    page.goto_hash("#/policies")
    results = page.evaluate(PARITY_JS)
    assert results
    failed = [r for r in results if not r["ok"]]
    assert not failed, failed


def test_test_hook_is_read_only(page: Any) -> None:
    page.goto_hash("#/queue")
    assert page.evaluate("() => { try { window.__docket = null } catch (e) {} return window.__docket !== null }")
    assert page.evaluate("() => Object.isFrozen(window.__docket)")


def test_keyboard_moves_and_opens(page: Any) -> None:
    page.goto_hash("#/queue")
    page.keyboard.press("j")
    selected = page.locator("tr[data-id][aria-selected=true]").get_attribute("data-id")
    assert selected == rows(page).nth(1).get_attribute("data-id")
    page.keyboard.press("k")
    assert page.locator("tr[data-id][aria-selected=true]").get_attribute("data-id") == rows(page).nth(0).get_attribute("data-id")
    last = rows(page).last.get_attribute("data-id")
    page.keyboard.press("G")
    assert page.locator("tr[data-id][aria-selected=true]").get_attribute("data-id") == last
    page.keyboard.press("g")
    page.keyboard.press("j")
    page.keyboard.press("Enter")
    page.wait_for_function(f"() => location.hash === '#/case/{selected}'")


def test_case_has_a_title_and_escape_returns_to_the_queue(page: Any) -> None:
    page.goto_hash("#/queue")
    page.keyboard.press("Enter")
    page.wait_for_function("() => location.hash.startsWith('#/case/')")
    settle(page)
    assert page.get_by_role("heading", level=1).inner_text().strip()
    page.keyboard.press("Escape")
    page.wait_for_function("() => location.hash.startsWith('#/queue')")


def test_slash_focuses_the_search(page: Any) -> None:
    page.goto_hash("#/health")
    page.keyboard.press("/")
    page.wait_for_function("() => location.hash.startsWith('#/queue')")
    page.wait_for_function("() => document.activeElement?.id === 'queue-search'")
    page.keyboard.type("zzzz-no-such-posting")
    page.wait_for_function("() => location.hash.includes('q=zzzz')")
    settle(page)
    assert rows(page).count() == 0
    assert "No postings match" in page.locator("[data-slot=empty]").inner_text()
    page.keyboard.press("Escape")
    assert page.evaluate("() => document.activeElement?.id") != "queue-search"


def test_quick_confirm_can_be_undone(page: Any) -> None:
    page.goto_hash("#/queue")
    index, row = first_unreviewed(page)
    job_id = select_row(page, index)
    assert job_id == row["job_id"]
    page.keyboard.press(KEY[row["label"]])
    page.wait_for_selector(f"tr[data-id='{job_id}'] [data-slot=review][data-pending=true]")
    assert "undo" in page.locator("[data-sonner-toast]").inner_text().lower()
    page.keyboard.press("u")
    page.wait_for_selector(f"tr[data-id='{job_id}'] [data-slot=review][data-status=unreviewed]")
    page.wait_for_timeout(4500)
    assert page.evaluate(POSTING_JS, job_id)["review"] is None


def test_quick_confirm_is_recorded_when_the_window_closes(page: Any) -> None:
    page.goto_hash("#/queue")
    index, row = first_unreviewed(page)
    job_id = select_row(page, index)
    page.keyboard.press(KEY[row["label"]])
    page.wait_for_selector(f"tr[data-id='{job_id}'] [data-slot=review][data-pending=true]")
    page.wait_for_selector(f"tr[data-id='{job_id}'] [data-slot=review][data-status=confirmed]:not([data-pending])", timeout=10_000)
    review = page.evaluate(POSTING_JS, job_id)["review"]
    assert review["outcome"] == "confirmed" and review["decision"] == row["label"]


def test_another_label_opens_the_case_to_overturn(page: Any) -> None:
    page.goto_hash("#/queue")
    index, row = first_unreviewed(page)
    job_id = select_row(page, index)
    other = next(lbl for lbl in KEY if lbl != row["label"])
    page.keyboard.press(KEY[other])
    page.wait_for_function(f"() => location.hash === '#/case/{job_id}?review={other}'")
    assert page.evaluate(POSTING_JS, job_id)["review"] is None, "nothing is sent from the queue"


def test_overturn_needs_a_note(page: Any) -> None:
    page.goto_hash("#/queue?label=ALLOWED")
    index, _row = first_unreviewed(page)
    job_id = page.evaluate("(i) => window.__docket.state.queue.rows[i].job_id", index)
    page.goto_hash(f"#/case/{job_id}?review=NEEDS_REVIEW")
    form = page.locator("form[data-form=review]")
    assert form.get_attribute("data-mode") == "overturn"
    form.locator("button[type=submit]").click()
    assert "reason" in form.get_by_role("alert").inner_text().lower()
    form.get_by_label("Note").fill("Profile reads as copied from another employer.")
    form.locator("button[type=submit]").click()
    page.wait_for_function(f"() => location.hash !== '#/case/{job_id}?review=NEEDS_REVIEW'")
    review = page.evaluate(POSTING_JS, job_id)["review"]
    assert review["outcome"] == "overturned" and review["decision"] == "NEEDS_REVIEW"


def test_draft_saves_and_diffs_against_its_parent(page: Any) -> None:
    version = open_draft(page)
    word = f"checked{int(time.time())}"
    edited = page.evaluate(
        """(word) => {
          const ta = document.querySelector('textarea[aria-label="Policy YAML"]');
          const before = ta.value;
          ta.value = ta.value.replace(/The employer cannot be identified( \\([^)]*\\))?:/,
                                      `The employer cannot be identified (${word}):`);
          ta.dispatchEvent(new Event('input', { bubbles: true }));
          return ta.value !== before;
        }""",
        word,
    )
    if not edited:
        assert LIVE_URL, "the bundled draft has a §5 sentence to edit"
        pytest.skip("this draft has no §5 sentence to edit")
    page.wait_for_selector("[data-slot=save-status][data-state=dirty]")
    assert "Unsaved" in save_status(page).inner_text()
    page.keyboard.press("Control+s")
    page.wait_for_selector("[data-slot=save-status][data-state=saved]", timeout=10_000)
    assert save_status(page).inner_text().startswith("Saved")
    assert word in page.evaluate(POLICY_JS, version)["yaml"]
    page.get_by_role("tab", name="Diff").click()
    changed = page.locator("[data-diff-section='§5'][data-kind=changed]")
    changed.wait_for()
    assert word in "".join(changed.locator("ins").all_inner_texts())


def act_as(page: Any, name: str) -> None:
    page.locator("[data-action=act-as]").click()
    dialog = page.locator("[data-dialog=act-as]")
    dialog.wait_for()
    page.locator("#actor-name").fill(name)
    dialog.locator("button[type=submit]").click()
    dialog.wait_for(state="hidden")
    settle(page)


def test_act_as_names_the_reviewer(page: Any) -> None:
    page.goto_hash("#/queue")
    act_as(page, "ui-reviewer")
    assert "ui-reviewer" in page.locator("[data-action=act-as]").inner_text()
    index, row = first_unreviewed(page)
    job_id = select_row(page, index)
    page.keyboard.press(KEY[row["label"]])
    page.wait_for_selector(f"tr[data-id='{job_id}'] [data-slot=review][data-status=confirmed]:not([data-pending])", timeout=10_000)
    assert page.evaluate(POSTING_JS, job_id)["review"]["reviewer"] == "ui-reviewer"


GATE_SETTLED_JS = """() => {
  const g = document.querySelector('[data-slot=gate]');
  return Boolean(g) && !g.querySelector('[data-slot=gate-running]')
    && (g.dataset.ready === 'true' || Boolean(g.querySelector("[data-slot=gate-missing] [data-code=dry_run_errors]")));
}"""


def test_a_relabel_sample_dry_run_is_named(page: Any) -> None:
    version = open_draft(page)
    run_id = page.evaluate(
        "(v) => window.__docket.api.dryRun(v, { sample: 'relabel', limit: 50, baseline: 'rerun' }).then((r) => r.dry_run_id)", version)
    page.goto_hash(f"#/policies/{version}/dryrun")
    page.wait_for_selector("[data-slot=dry-run][data-status=done]", timeout=60_000)
    text = page.locator("[data-tab=dryrun]").inner_text()
    assert f"Dry run #{run_id}" in text
    assert "Re-label sample, " in text
    rail = page.get_by_role("navigation", name="Dry runs of this version").inner_text()
    assert "Re-label sample, " in rail
    assert not re.search(r"\brelabel, ", text + rail)
    page.get_by_role("tab", name="Publish").click()
    gate = page.locator("[data-slot=gate]")
    gate.wait_for()
    page.wait_for_function(GATE_SETTLED_JS, timeout=60_000)
    if gate.get_attribute("data-ready") != "true":
        assert LIVE_URL, "the bundled dry run has no failed items"
        return
    assert f"dry run #{run_id}: Re-label sample, " in gate.inner_text()


def test_publish_states_what_happens_and_needs_the_version(page: Any) -> None:
    version = open_draft(page)
    page.get_by_role("tab", name="Publish").click()
    gate = page.locator("[data-slot=gate]")
    gate.wait_for()
    statement = page.locator("[data-slot=statement]").inner_text()
    assert f"{version} becomes the active policy" in statement
    assert "is labeled again" in statement or "No re-label" in statement
    assert "behind a breaker" in statement
    assert "exactly this content" in gate.inner_text()
    publish = page.get_by_role("button", name=f"Publish {version}…")
    if gate.get_attribute("data-ready") != "true":
        assert publish.is_disabled()
        assert "Not ready to publish" in gate.inner_text()
        assert gate.locator("[data-slot=gate-missing] li").count() >= 1
        gate.get_by_role("button", name="Run the dry run").click()
        page.wait_for_function(GATE_SETTLED_JS, timeout=600_000)
        if gate.get_attribute("data-ready") != "true":
            assert LIVE_URL, "the bundled dry run has no failed items"
            assert "failed" in gate.inner_text()
            assert publish.is_disabled()
            return
    assert "Ready to publish" in gate.inner_text()
    publish.click()
    dialog = page.get_by_role("dialog")
    typed = dialog.get_by_label(re.compile(r"to publish it"))
    submit = dialog.get_by_role("button", name=f"Publish {version}", exact=True)
    assert submit.is_disabled()
    typed.fill("v0")
    assert submit.is_disabled()
    typed.fill(version)
    submit.click()
    dialog.wait_for(state="hidden")
    page.wait_for_selector(f"[data-screen=policies][data-version='{version}'][data-status=published]")
    assert page.evaluate("() => window.__docket.state.activeVersion") == version
    assert page.get_by_role("tab", name="Re-label").get_attribute("aria-selected") == "true"
    page.wait_for_selector("[data-relabel] [data-slot=job-status]")
    assert page.locator("[data-relabel] [data-slot=job-status]").first.inner_text() in ("selecting", "running", "done")
