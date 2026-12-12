from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from labeler.app.api import create_app
from labeler.app.db import Database
from labeler.app.jobs.runner import Stack
from labeler.app.seed import seed_policies
from labeler.llm.fake import assessment
from labeler.llm.faults import FaultyClient
from labeler.policy import dump_policy
from tests.jobs_support import EV3, T1, PostingModel, kafka_settings, new_bus, wait_for
from tests.test_app_support import MKT, review, test_v1

SCAM_PHRASE = "forward them by Western Union"
KSCAM = ("Receive customer payments into your account and forward them by Western Union. Earn $900 a week from home. "
         "You need a bank account and a phone; we send the payment details each morning and you keep ten percent of "
         "every transfer. Start this week, no interview.")
KSCAM_EDITED = KSCAM.replace("Western Union", "MoneyGram")
KPLAIN = "We build accounting software. Salary and benefits listed on our careers page."


class PhraseModel(PostingModel):
    def answer(self, model_key: str, text: str) -> str:
        if SCAM_PHRASE in text:
            return assessment(self.policy, "VIOLATING", 0.95, s3=EV3)
        return assessment(self.policy, "ALLOWED", 0.99)


def _p(job_id: str, description: str, **kw) -> dict:
    return {"job_id": job_id, "title": "Payments assistant", "company_profile": "Acme", "description": description} | kw


@pytest.fixture
def kdb(tmp_path):
    settings = kafka_settings(tmp_path)
    pdir = tmp_path / "policies"
    pdir.mkdir(exist_ok=True)
    (pdir / "v1.yaml").write_text("# test pack\n" + dump_policy(test_v1()))
    d = Database(settings.database_url)
    d.migrate()
    seed_policies(d, pdir)
    return settings, d


def _state(api: TestClient, job_id: str) -> tuple:
    got = api.get(f"/v1/postings/{job_id}", headers=MKT).json()
    return got.get("final_label"), got.get("label_state")


def _label_of(db: Database, job_id: str):
    return db.conn().execute("SELECT l.label, l.decided_by FROM postings p JOIN labels l ON l.id = p.current_label_id "
                             "WHERE p.job_id = ?", (job_id,)).fetchone()


def test_resends_and_edits_on_the_kafka_transport(kdb):
    settings, db = kdb
    model = PhraseModel()
    with Stack(settings, db, bus=new_bus(), inner=model):
        api = TestClient(create_app(settings, db))
        assert api.post("/v1/postings", json=_p("job-k1", KSCAM), headers=MKT).status_code == 202
        assert wait_for(lambda: _state(api, "job-k1") == ("VIOLATING", "labeled"))
        assert review(api, "job-k1", "VIOLATING", ["§3"]).status_code == 200
        calls = model.count()

        assert api.post("/v1/postings", json=_p("job-k1", KSCAM), headers=MKT).json()["action"] == "unchanged"

        assert api.post("/v1/postings", json=_p("job-k1", KSCAM_EDITED), headers=MKT).json()["action"] == "edited"
        assert wait_for(lambda: _state(api, "job-k1") == ("ALLOWED", "labeled"))
        assert model.count() == calls + 1 and _label_of(db, "job-k1")["label"] == "ALLOWED"

        assert api.post("/v1/postings", json=_p("job-k2", KSCAM, location="US, NY, New York"), headers=MKT).json()["action"] == "new"
        assert wait_for(lambda: _state(api, "job-k2") == ("VIOLATING", "labeled")) and model.count() > calls + 1
        assert wait_for(lambda: db.conn().execute("SELECT COUNT(*) FROM queue_jobs WHERE status NOT IN ('done', 'dead')").fetchone()[0] == 0)


def test_an_edit_during_a_tier1_outage_is_pending_until_labeled_on_the_kafka_transport(kdb):
    settings, db = kdb
    model = FaultyClient(PhraseModel(), {})
    with Stack(settings, db, bus=new_bus(), inner=model):
        api = TestClient(create_app(settings, db))
        api.post("/v1/postings", json=_p("job-a1", KPLAIN), headers=MKT)
        assert wait_for(lambda: _state(api, "job-a1") == ("ALLOWED", "labeled"))

        model.set_plan({"server_error": 1.0, "only_models": [T1]})
        api.post("/v1/postings", json=_p("job-a1", KPLAIN + " Receive customer payments and forward them by Western Union."), headers=MKT)
        new_hash = api.get("/v1/postings/job-a1", headers=MKT).json()["content_hash"]
        assert wait_for(lambda: model.injected["server_error"] >= 2)
        assert _state(api, "job-a1") == (None, "pending")

        model.set_plan({})
        assert wait_for(lambda: _state(api, "job-a1") == ("VIOLATING", "labeled"), timeout=30)
        got = api.get("/v1/postings/job-a1", headers=MKT).json()
        assert got["content_hash"] == new_hash and got["result"]["content_hash"] == new_hash
