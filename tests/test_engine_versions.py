from __future__ import annotations

import importlib.metadata

import pytest

from labeler import pipeline
from labeler.agent import prompt
from labeler.app.repositories import LabelRepo
from tests.jobs_support import ENGINE, PostingModel, build_test_cascade
from tests.test_app_support import ADMIN, ANALYST, MKT, PLAIN, DrivingWorker, make_settings, posting


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path, engine=ENGINE)


@pytest.fixture
def fresh_fingerprint():
    yield
    prompt._system_text.cache_clear()
    pipeline._code_and_artifacts.cache_clear()


def _relabel(client, worker) -> dict:
    r = client.post("/v1/relabel", json={"since_days": 30, "scope": "all"}, headers=ADMIN)
    assert r.status_code == 202, r.text
    worker.run_until_idle()
    return client.get(f"/v1/relabel/{r.json()['relabel_job_id']}", headers=ANALYST).json()


def _current_engine(db, job_id: str) -> str:
    return db.conn().execute("SELECT l.engine_hash FROM postings p JOIN labels l ON l.id = p.current_label_id "
                             "WHERE p.job_id = ?", (job_id,)).fetchone()[0]


@pytest.mark.parametrize("change", ["method_text", "library_version"])
def test_a_changed_fingerprinted_input_is_a_new_engine_and_a_relabel_runs_it(settings, db, client, monkeypatch,
                                                                            fresh_fingerprint, change):
    model = PostingModel()
    before = DrivingWorker(settings, db, engine=build_test_cascade(client=model), threads=1, worker_id="before")
    client.post("/v1/postings", json=posting("e1", PLAIN), headers=MKT)
    before.run_until_idle()
    calls = len(model.calls)
    assert calls > 0 and _current_engine(db, "e1") == before.engine_hash
    same = _relabel(client, before)
    assert (same["status"], same["selected"], same["skipped"]) == ("done", 1, 1) and len(model.calls) == calls

    if change == "method_text":
        monkeypatch.setattr(prompt, "METHOD", prompt.METHOD + "\n7. Read the posting twice.")
        prompt._system_text.cache_clear()
    else:
        real = importlib.metadata.version
        monkeypatch.setattr(importlib.metadata, "version", lambda lib: "999.0" if lib == "pydantic" else real(lib))
        pipeline._code_and_artifacts.cache_clear()
    engine = build_test_cascade(client=model)
    with db.write() as c:
        new_hash = LabelRepo(c).ensure_engine(engine.describe(), settings.engine)
    assert new_hash != before.engine_hash

    after = DrivingWorker(settings, db, engine=engine, threads=1, worker_id="after")
    assert after.engine_hash == new_hash
    ran = _relabel(client, after)
    assert (ran["status"], ran["selected"], ran["skipped"]) == ("done", 1, 0)
    assert len(model.calls) == 2 * calls
    assert _current_engine(db, "e1") == new_hash
    rows = db.conn().execute("SELECT engine_hash FROM labels WHERE job_id = 'e1' ORDER BY id").fetchall()
    assert [r[0] for r in rows] == [before.engine_hash, new_hash]


def _late_label(db, job_id: str, engine_hash: str) -> tuple[int, bool]:
    from labeler.schemas import LabelResult

    with db.write() as c:
        cur = c.execute("SELECT l.* FROM postings p JOIN labels l ON l.id = p.current_label_id WHERE p.job_id = ?", (job_id,)).fetchone()
        repo = LabelRepo(c)
        lid = repo.insert(LabelResult.model_validate_json(cur["result"]), content_hash=cur["content_hash"], policy_hash=cur["policy_hash"],
                          policy_epoch=cur["policy_epoch"], engine_hash=engine_hash, origin="late")
        return lid, repo.promote(job_id, lid, cur["content_hash"], cur["policy_epoch"])


def test_at_an_equal_epoch_an_older_engines_label_does_not_replace_a_newer_ones(settings, db, client, monkeypatch, fresh_fingerprint):
    import time

    model = PostingModel()
    old_engine = build_test_cascade(client=model)
    old = DrivingWorker(settings, db, engine=old_engine, threads=1, worker_id="old")
    monkeypatch.setattr(prompt, "METHOD", prompt.METHOD + "\n7. Read the posting twice.")
    prompt._system_text.cache_clear()
    time.sleep(0.005)
    new = DrivingWorker(settings, db, engine=build_test_cascade(client=model), threads=1, worker_id="new")
    assert new.engine_hash != old.engine_hash
    client.post("/v1/postings", json=posting("w1", PLAIN), headers=MKT)
    new.run_until_idle()
    assert _current_engine(db, "w1") == new.engine_hash

    lid, promoted = _late_label(db, "w1", old.engine_hash)
    assert lid is not None and not promoted and _current_engine(db, "w1") == new.engine_hash
    _, promoted = _late_label(db, "w1", new.engine_hash)
    assert promoted

    monkeypatch.undo()
    prompt._system_text.cache_clear()
    time.sleep(0.005)
    back = DrivingWorker(settings, db, engine=build_test_cascade(client=model), threads=1, worker_id="old-again")
    assert back.engine_hash == old.engine_hash
    _, promoted = _late_label(db, "w1", old.engine_hash)
    assert promoted and _current_engine(db, "w1") == old.engine_hash


def test_engines_not_started_by_a_process_are_not_ordered(settings, db, client):
    worker = DrivingWorker(settings, db, engine=build_test_cascade(client=PostingModel()), threads=1, worker_id="w")
    client.post("/v1/postings", json=posting("w2", PLAIN), headers=MKT)
    worker.run_until_idle()
    with db.write() as c:
        manual = LabelRepo(c).ensure_engine({"name": "manual"}, "manual")
    assert db.conn().execute("SELECT deployed_at FROM engines WHERE hash = ?", (manual,)).fetchone()[0] is None
    _, promoted = _late_label(db, "w2", manual)
    assert promoted and _current_engine(db, "w2") == manual
    _, promoted = _late_label(db, "w2", worker.engine_hash)
    assert promoted
