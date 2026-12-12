from __future__ import annotations

import inspect
import json

import pytest

from labeler import REPO_ROOT
from labeler.intake import GOLDEN_N, GOLDEN_PATH, golden_items, golden_postings, sdk_retry_schedule
from labeler.llm import client as llm_client

GOLDEN = json.loads(GOLDEN_PATH.read_text())
MODELS_BUILT = (REPO_ROOT / "models" / "MANIFEST.json").exists()


@pytest.mark.skipif(not MODELS_BUILT, reason="models/ not built")
def test_tier0_outputs_match_the_golden_file():
    want = GOLDEN["items"]
    got = golden_items(golden_postings())
    assert len(want) == GOLDEN_N and [g["job_id"] for g in got] == [w["job_id"] for w in want]
    for g, w in zip(got, want, strict=True):
        assert g["risk"] == pytest.approx(w["risk"], abs=1e-6, rel=0), g["job_id"]
        assert g["hints"] == w["hints"], g["job_id"]
        assert g["detector_flags"] == w["detector_flags"], g["job_id"]


def test_sdk_retry_settings_are_pinned():
    assert inspect.signature(llm_client.LLMClient).parameters["max_retries"].default == llm_client.MAX_RETRIES
    built = llm_client.LLMClient(mode="replay", spend_log=None).sdk
    assert built.max_retries == llm_client.MAX_RETRIES
    assert sdk_retry_schedule() == GOLDEN["sdk_retry"]
