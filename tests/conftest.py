from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from labeler.app.api import create_app
from labeler.app.db import Database
from labeler.app.fake_engine import FakeEngine
from labeler.app.seed import seed_policies
from labeler.app.settings import Settings
from labeler.app.worker import Worker
from labeler.policy import dump_policy
from tests import pg_support
from tests.test_app_support import DrivingWorker, make_settings, test_v1


@pytest.fixture(autouse=True)
def _isolated_databases(monkeypatch):
    opened: list[Database] = []
    init = Database.__init__

    def tracking_init(self, *args, **kwargs):
        init(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(Database, "__init__", tracking_init)
    yield
    for d in opened:
        d.close()
    pg_support.drop_test_databases()


@pytest.fixture(scope="session", autouse=True)
def _template_database():
    yield
    pg_support.drop_template()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def db(settings, tmp_path) -> Database:
    pdir = tmp_path / "policies"
    pdir.mkdir(exist_ok=True)
    (pdir / "v1.yaml").write_text("# Test policy pack: the brief's v1 with pinned hints.\n" + dump_policy(test_v1()))
    d = Database(settings.database_url)
    d.migrate()
    seed_policies(d, pdir)
    return d


@pytest.fixture
def client(settings, db) -> TestClient:
    return TestClient(create_app(settings, db))


@pytest.fixture
def worker(settings, db) -> Worker:
    return DrivingWorker(settings, db, engine=FakeEngine(), threads=2, worker_id="test-worker")
