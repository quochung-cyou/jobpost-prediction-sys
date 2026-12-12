from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from labeler import REPO_ROOT

API = os.environ.get("LABELER_E2E_API", "").rstrip("/")
KEYCLOAK = os.environ.get("LABELER_E2E_KEYCLOAK", "http://localhost:8080").rstrip("/")
REALM = f"{KEYCLOAK}/realms/docket"
OUT = Path(os.environ.get("LABELER_E2E_OUT", REPO_ROOT / "experiments" / "24_keycloak"))
SECRET = os.environ.get("LABELER_E2E_MARKETPLACE_SECRET", "marketplace-dev-secret")
RENEW_SECONDS = float(os.environ.get("LABELER_E2E_RENEW_SECONDS", "0"))
USERS = {"ana": "ana-docket-demo", "paul": "paul-docket-demo"}
CHROMIUM_ARGS = ["--no-sandbox", "--disable-gpu"]

pytestmark = pytest.mark.skipif(not API, reason="needs a running stack: LABELER_E2E_API (experiments/24_keycloak/run.sh)")

RESULTS: dict[str, Any] = {}


def claims_of(token: str) -> dict[str, Any]:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def summary(c: dict[str, Any]) -> dict[str, Any]:
    keep = ("iss", "aud", "azp", "typ", "preferred_username", "scope")
    return {k: c.get(k) for k in keep} | {"realm_roles": sorted(c.get("realm_access", {}).get("roles", [])), "lifetime_s": c["exp"] - c["iat"]}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module", autouse=True)
def stack():
    end = time.time() + float(os.environ.get("LABELER_E2E_READY_SECONDS", "900"))
    while True:
        try:
            if httpx.get(f"{API}/healthz", timeout=3).status_code in (200, 503) and \
                    httpx.get(f"{REALM}/.well-known/openid-configuration", timeout=3).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if time.time() > end:
            pytest.fail("the stack did not come up")
        time.sleep(3)
    disc = httpx.get(f"{REALM}/.well-known/openid-configuration", timeout=10).json()
    RESULTS["ran_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    RESULTS["keycloak"] = {k: disc.get(k) for k in ("issuer", "jwks_uri", "code_challenge_methods_supported")}
    RESULTS["api_auth_config"] = httpx.get(f"{API}/v1/auth/config", timeout=10).json()
    yield
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=2) + "\n")


def test_marketplace_client_credentials():
    tok = httpx.post(f"{REALM}/protocol/openid-connect/token", timeout=10,
                     data={"grant_type": "client_credentials", "client_id": "marketplace", "client_secret": SECRET})
    assert tok.status_code == 200, tok.text
    token = tok.json()["access_token"]
    claims = claims_of(token)
    assert claims["iss"] == RESULTS["keycloak"]["issuer"] == RESULTS["api_auth_config"]["authority"]
    assert claims["azp"] == "marketplace" and "marketplace" in claims["realm_access"]["roles"]
    posting = {"job_id": "e2e-kc-1", "title": "Warehouse associate", "company_profile": "Acme Logistics",
               "description": "Join our warehouse team in Leeds. Day shifts, paid weekly, no fees of any kind."}
    none = httpx.post(f"{API}/v1/postings", json=posting, timeout=10)
    tampered = httpx.post(f"{API}/v1/postings", json=posting, timeout=10, headers=bearer(token[:-6] + "AAAAAA"))
    ok = httpx.post(f"{API}/v1/postings", json=posting, timeout=30, headers=bearer(token))
    back = httpx.get(f"{API}/v1/postings/e2e-kc-1", timeout=10, headers=bearer(token))
    queue = httpx.get(f"{API}/v1/labels", timeout=10, headers=bearer(token))
    RESULTS["marketplace"] = {
        "token": summary(claims),
        "submit_without_token": [none.status_code, none.json().get("detail"), none.headers.get("www-authenticate")],
        "submit_with_tampered_signature": [tampered.status_code, tampered.json().get("detail")],
        "submit_with_token": [ok.status_code, ok.json()],
        "read_back": [back.status_code, back.json().get("job_id"), back.json().get("status")],
        "read_queue": [queue.status_code, queue.json().get("detail")],
    }
    assert none.status_code == 401 and none.headers["www-authenticate"].startswith("Bearer")
    assert tampered.status_code == 401
    assert ok.status_code == 202, ok.text
    assert back.status_code == 200 and back.json()["job_id"] == "e2e-kc-1"
    assert queue.status_code == 403


@pytest.fixture(scope="module")
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch(args=CHROMIUM_ARGS)
        ctx = b.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, color_scheme="light")
        pg = ctx.new_page()
        errors: list[str] = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        yield pg
        RESULTS["page_errors"] = errors
        ctx.close()
        b.close()
        assert not errors, errors


def settle(page: Any) -> None:
    page.wait_for_function("() => window.__docket && window.__docket.ready()", timeout=60_000)
    page.evaluate("() => document.fonts.ready.then(() => true)")
    page.wait_for_timeout(400)


def session_user(page: Any) -> dict[str, Any]:
    raw = page.evaluate("() => Object.keys(sessionStorage).filter(k => k.startsWith('oidc.user:')).map(k => sessionStorage.getItem(k))[0]")
    return json.loads(raw)


def sign_in(page: Any, user: str, shot: str | None = None) -> None:
    page.goto(f"{API}/#/queue")
    page.wait_for_url(f"{REALM}/protocol/openid-connect/auth*", timeout=60_000)
    page.wait_for_selector("#username", timeout=30_000)
    if shot:
        page.screenshot(path=str(OUT / shot))
    page.fill("#username", user)
    page.fill("#password", USERS[user])
    page.click("#kc-login")
    page.wait_for_url(f"{API}/#/queue*", timeout=60_000)
    page.wait_for_selector(f'[data-slot="account"][data-user="{user}"]', timeout=60_000)
    settle(page)


def test_ana_signs_in_through_keycloak_and_lands_on_the_queue(page):
    OUT.mkdir(parents=True, exist_ok=True)
    sign_in(page, "ana", "keycloak-sign-in.png")
    page.wait_for_selector('[data-screen="queue"] tr[data-id]', timeout=60_000)
    settle(page)
    page.screenshot(path=str(OUT / "queue-signed-in-ana.png"))
    page.locator("header").first.screenshot(path=str(OUT / "queue-header-ana.png"))
    stored = session_user(page)
    RESULTS["ana"] = {
        "url_after_sign_in": page.url,
        "header": [page.inner_text('[data-slot="account-name"]'), page.inner_text('[data-slot="account-roles"]')],
        "queue_rows": page.locator('[data-screen="queue"] tr[data-id]').count(),
        "token": summary(claims_of(stored["access_token"])),
        "refresh_token_kept": bool(stored.get("refresh_token")),
    }
    assert RESULTS["ana"]["header"] == ["ana", "Analyst"]
    assert RESULTS["ana"]["token"]["azp"] == "docket-web" and "docket-api" in RESULTS["ana"]["token"]["aud"]


def test_ana_may_review_but_not_submit_or_publish(page):
    h = bearer(session_user(page)["access_token"])
    me = httpx.get(f"{API}/v1/me", headers=h, timeout=10).json()
    posting = {"job_id": "e2e-kc-2", "title": "Analyst try", "company_profile": "Acme", "description": "An analyst may not submit postings."}
    submit = httpx.post(f"{API}/v1/postings", json=posting, headers=h, timeout=10)
    items = httpx.get(f"{API}/v1/labels", params={"label": "VIOLATING", "limit": 20}, headers=h, timeout=10)
    item = next(i for i in items.json()["items"] if i["policy_sections"] and not i["reviewers"])
    httpx.post(f"{API}/v1/claims", json={"job_id": item["job_id"]}, headers=h, timeout=10)
    seen = httpx.get(f"{API}/v1/postings/{item['job_id']}", headers=h, timeout=10).json()
    review = httpx.post(f"{API}/v1/labels/{item['job_id']}/review", headers=h, timeout=10,
                        json={"decision": "VIOLATING", "sections": item["policy_sections"], "label_id": item["label_id"],
                              "content_hash": seen["content_hash"], "note": "confirmed in the end-to-end sign-in check"})
    after = httpx.get(f"{API}/v1/postings/{item['job_id']}", headers=h, timeout=10).json()
    page.goto(f"{API}/#/policies/v2/publish")
    page.wait_for_selector('[data-gate="publish"]', timeout=30_000)
    settle(page)
    page.screenshot(path=str(OUT / "publish-gate-ana.png"))
    RESULTS["ana"] |= {
        "me": {k: me.get(k) for k in ("name", "role", "roles", "kid")},
        "submit": [submit.status_code, submit.json().get("detail")],
        "labels": items.status_code,
        "review": [review.status_code, item["job_id"], [r.get("reviewer") for r in after.get("reviews", [])]],
        "publish_gate_shown": page.locator('[data-gate="publish"]').count() == 1,
    }
    assert me["name"] == "ana" and me["roles"] == ["analyst"]
    assert submit.status_code == 403 and items.status_code == 200
    assert review.status_code == 200, review.text
    assert [r["reviewer"] for r in after["reviews"]] == ["ana"]
    assert RESULTS["ana"]["publish_gate_shown"]


@pytest.mark.skipif(RENEW_SECONDS <= 0, reason="LABELER_E2E_RENEW_SECONDS not set (the wait is about five minutes)")
def test_the_app_renews_the_token_silently(page):
    page.goto(f"{API}/#/queue")
    settle(page)
    first = session_user(page)
    t0 = time.time()
    new = first
    while time.time() - t0 < RENEW_SECONDS and new["access_token"] == first["access_token"]:
        page.wait_for_timeout(5000)
        new = session_user(page)
    page.reload()
    settle(page)
    labels = httpx.get(f"{API}/v1/labels", headers=bearer(new["access_token"]), timeout=10)
    RESULTS["silent_renewal"] = {
        "renewed": new["access_token"] != first["access_token"],
        "after_seconds": round(time.time() - t0, 1),
        "old_expires_at": first.get("expires_at"),
        "new_expires_at": new.get("expires_at"),
        "same_session": claims_of(new["access_token"]).get("sid") == claims_of(first["access_token"]).get("sid"),
        "api_with_new_token": labels.status_code,
        "signed_in_after_reload": page.locator('[data-slot="account"][data-user="ana"]').count() == 1,
    }
    assert RESULTS["silent_renewal"]["renewed"] and labels.status_code == 200
    assert RESULTS["silent_renewal"]["signed_in_after_reload"]


def test_sign_out_then_paul_has_both_roles_and_may_publish(page):
    page.goto(f"{API}/#/queue")
    settle(page)
    page.click('[data-action="sign-out"]')
    page.wait_for_url(f"{REALM}/protocol/openid-connect/auth*", timeout=60_000)
    page.wait_for_selector("#username", timeout=30_000)
    RESULTS["sign_out"] = {"ends_on": page.url.split("?")[0]}
    sign_in(page, "paul")
    header = [page.inner_text('[data-slot="account-name"]'), page.inner_text('[data-slot="account-roles"]')]
    page.goto(f"{API}/#/policies/v2/publish")
    settle(page)
    page.screenshot(path=str(OUT / "publish-paul.png"))
    RESULTS["paul"] = {"header": header, "publish_gate_shown": page.locator('[data-gate="publish"]').count() == 1}
    assert header == ["paul", "Analyst · Policy admin"]
    assert not RESULTS["paul"]["publish_gate_shown"]
