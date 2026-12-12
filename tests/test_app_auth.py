from __future__ import annotations

import time

import jwt
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from labeler.app import marketplace
from labeler.app.api import create_app
from labeler.app.auth import ROLE_GRANTS, AuthError, Jwks, TokenVerifier
from labeler.app.fake_engine import FakeEngine
from labeler.app.worker import Worker
from labeler.schemas import Posting
from tests.realm import ISSUER, REALM, Realm, new_key
from tests.test_app_support import ADMIN, ANALYST, CHAT, FEE, MKT, PLAIN, make_settings, posting, review


def _detail(r) -> str:
    return r.json()["detail"]


def test_a_missing_token_is_401_with_a_bearer_challenge(client):
    for headers in (
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic YW5hOmFuYQ=="},
        {"X-API-Key": "a-static-key"},
    ):
        r = client.get("/v1/labels", headers=headers)
        assert r.status_code == 401, headers
        assert r.headers["WWW-Authenticate"] == 'Bearer realm="docket"'
    assert client.post("/v1/postings", json=posting("1", PLAIN)).status_code == 401
    assert client.get("/v1/labels", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_a_bad_signature_is_401(client):
    forged = REALM.token("ann", ["analyst"], key=new_key())
    r = client.get("/v1/labels", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401 and "signature" in _detail(r)
    assert 'error="invalid_token"' in r.headers["WWW-Authenticate"]
    head, _body, sig = REALM.token("ann", ["analyst"]).split(".")
    other = REALM.token("ann", ["analyst", "policy_admin"]).split(".")[1]
    assert (
        client.get("/v1/labels", headers={"Authorization": f"Bearer {head}.{other}.{sig}"}).status_code == 401
    )
    claims = jwt.decode(REALM.token("ann", ["analyst"]), options={"verify_signature": False})
    for token in (
        jwt.encode(claims, "secret-of-64-bytes-" * 4, algorithm="HS256", headers={"kid": REALM.kid}),
        jwt.encode(claims, None, algorithm="none", headers={"kid": REALM.kid}),
    ):
        r = client.get("/v1/labels", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401 and "RS256 only" in _detail(r)


def test_a_wrong_issuer_is_401(client):
    for iss in ("http://keycloak.test/realms/other", "https://evil.example/realms/docket", ISSUER + "/"):
        r = client.get("/v1/labels", headers=REALM.headers("ann", ["analyst"], iss=iss))
        assert r.status_code == 401 and "not issued by" in _detail(r), iss


def test_an_expired_token_is_401_within_the_leeway_it_passes(client):
    old = REALM.headers("ann", ["analyst"], issued=time.time() - 3600, lifetime=300)
    r = client.get("/v1/labels", headers=old)
    assert r.status_code == 401 and _detail(r) == "the token has expired"
    skew = REALM.headers(
        "ann", ["analyst"], issued=time.time() - 310, lifetime=300
    )
    assert client.get("/v1/labels", headers=skew).status_code == 200
    early = REALM.headers("ann", ["analyst"], nbf=int(time.time()) + 600)
    assert client.get("/v1/labels", headers=early).status_code == 401


def test_a_role_the_endpoint_does_not_grant_is_403(client):
    r = client.post("/v1/postings", json=posting("1", PLAIN), headers=ANALYST)
    assert r.status_code == 403 and _detail(r) == "ann (analyst) may not submit"
    assert 'error="insufficient_scope"' in r.headers["WWW-Authenticate"]
    assert (
        client.get("/v1/labels", headers=MKT).status_code == 403
    )
    assert client.post("/v1/policies", json={"parent_version": "v1"}, headers=ANALYST).status_code == 403
    assert client.post("/v1/policies/v1/publish", json={}, headers=ANALYST).status_code == 403
    nobody = REALM.headers("eve", [])
    r = client.get("/v1/labels", headers=nobody)
    assert r.status_code == 403 and "no role of this API" in _detail(r)


def test_a_token_for_another_audience_or_client_is_401(client):
    r = client.get("/v1/labels", headers=REALM.headers("ann", ["analyst"], aud="account"))
    assert r.status_code == 401 and "audience" in _detail(r)
    r = client.get("/v1/labels", headers=REALM.headers("ann", ["analyst"], azp="grafana"))
    assert r.status_code == 401 and "client 'grafana'" in _detail(r)
    r = client.get("/v1/labels", headers=REALM.headers("ann", ["analyst"], typ="ID"))
    assert r.status_code == 401 and "not an access token" in _detail(r)
    no_name = REALM.token("ann", ["analyst"])
    claims = jwt.decode(no_name, options={"verify_signature": False})
    del claims["preferred_username"]
    token = jwt.encode(claims, REALM.private[REALM.kid], algorithm="RS256", headers={"kid": REALM.kid})
    assert client.get("/v1/labels", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_roles_map_onto_the_permissions(client, worker):
    assert client.post("/v1/postings", json=posting("r1", FEE), headers=MKT).status_code == 202
    worker.run_until_idle()
    assert client.get("/v1/postings/r1", headers=MKT).status_code == 200
    assert client.get("/v1/labels", headers=ANALYST).status_code == 200
    assert review(client, "r1", "VIOLATING", ["§1"], ANALYST).status_code == 200
    assert (
        client.post("/v1/policies", json={"parent_version": "v1"}, headers=ADMIN).status_code == 201
    )
    both = REALM.headers("ops", ["marketplace", "analyst"], azp="marketplace")
    assert client.post("/v1/postings", json=posting("r2", PLAIN), headers=both).status_code == 202
    assert client.get("/v1/labels", headers=both).status_code == 200


def test_the_reviewer_is_the_tokens_preferred_username(client, worker):
    client.post("/v1/postings", json=posting("p1", FEE), headers=MKT)
    worker.run_until_idle()
    ana = REALM.headers("ana", ["analyst"])
    spoof = ana | {"X-Labeler-Actor": "paul"}
    assert review(client, "p1", "VIOLATING", ["§1"], spoof, note="fee").status_code == 200
    reviews = client.get("/v1/postings/p1", headers=ANALYST).json()["reviews"]
    assert [r["reviewer"] for r in reviews] == ["ana"]
    me = client.get("/v1/me", headers=ana).json()
    assert (me["name"], me["role"], me["roles"], me["kid"]) == ("ana", "analyst", ["analyst"], "docket-web")


def test_the_jwks_is_cached_and_a_rotated_key_is_fetched_once(tmp_path, db):
    realm = Realm()
    client = TestClient(create_app(make_settings(tmp_path, oidc=realm.oidc(jwks_min_refresh_seconds=0)), db))
    for _ in range(5):
        assert client.get("/v1/labels", headers=realm.headers("ann", ["analyst"])).status_code == 200
    assert realm.fetches == 1
    new = realm.add_key()
    for _ in range(3):
        assert client.get("/v1/labels", headers=realm.headers("ann", ["analyst"], kid=new)).status_code == 200
    assert realm.fetches == 2
    assert (
        client.get("/v1/labels", headers=realm.headers("ann", ["analyst"])).status_code == 200
    )
    unknown = REALM.token("ann", ["analyst"], kid=REALM.kid)
    r = client.get("/v1/labels", headers={"Authorization": f"Bearer {unknown}"})
    assert r.status_code == 401 and "unknown key" in _detail(r)


def test_unknown_kids_cannot_make_the_api_hammer_the_jwks_endpoint():
    realm = Realm()
    clock = [1000.0]
    jwks = Jwks(realm.url, ttl=300, min_refresh=10, clock=lambda: clock[0])
    v = TokenVerifier(realm.oidc(), jwks)
    assert v.principal(realm.token("ann", ["analyst"])).name == "ann"
    for i in range(20):
        with pytest.raises(AuthError, match="unknown key"):
            jwks.key(f"random-{i}")
    assert realm.fetches == 1
    clock[0] += 11
    with pytest.raises(AuthError, match="unknown key"):
        jwks.key("random-x")
    assert realm.fetches == 2
    clock[0] += 400
    v.principal(realm.token("ann", ["analyst"]))
    assert realm.fetches == 3


def test_keycloak_down_keeps_cached_keys_and_503s_for_unknown_ones():
    realm = Realm()
    clock = [0.0]
    jwks = Jwks(realm.url, ttl=60, min_refresh=5, timeout=1, clock=lambda: clock[0])
    v = TokenVerifier(realm.oidc(), jwks)
    v.principal(realm.token("ann", ["analyst"]))
    jwks.url = "http://127.0.0.1:9/unreachable"
    clock[0] += 120
    assert v.principal(realm.token("ann", ["analyst"])).name == "ann"
    never = Jwks("http://127.0.0.1:9/unreachable", timeout=1)
    with pytest.raises(AuthError) as exc:
        TokenVerifier(realm.oidc(), never).principal(realm.token("ann", ["analyst"]))
    assert exc.value.status == 503


def test_the_ui_reads_how_to_sign_in(client):
    cfg = client.get("/v1/auth/config").json()
    assert cfg == {"mode": "oidc", "authority": ISSUER, "client_id": "docket-web", "scope": "openid profile"}


INTERNAL = {
    "reviewer",
    "note",
    "notes",
    "rationale",
    "route",
    "route_steps",
    "decided_by",
    "signals",
    "injection_flags",
    "errors",
    "origin",
    "cost_usd",
    "tokens",
    "latency_ms",
    "e2e_ms",
    "queue_wait_ms",
    "engine_latency_ms",
    "timing",
    "label_id",
    "review_id",
    "policy_epoch",
    "policy_hash",
    "engine_hash",
    "gold",
    "split",
    "source",
    "previous_label_id",
}


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def _api_routes(routes) -> list[APIRoute]:
    out = []
    for route in routes:
        if isinstance(route, APIRoute):
            out.append(route)
        elif getattr(route, "original_router", None) is not None:
            out += _api_routes(route.original_router.routes)
    return out


def _marketplace_routes(app) -> set[tuple[str, str]]:
    grants = ROLE_GRANTS["marketplace"]
    out = set()
    for route in _api_routes(app.routes):
        for dep in route.dependant.dependencies:
            name = getattr(dep.call, "__name__", "")
            if name.startswith("require_") and name.removeprefix("require_") in grants:
                out |= {(m, route.path) for m in route.methods}
    return out


def test_every_marketplace_response_fits_the_marketplace_model(tmp_path, db):
    s = make_settings(tmp_path, max_attempts=1)
    app = create_app(s, db)
    client = TestClient(app)
    worker = Worker(s, db, engine=FakeEngine(fail_job_ids=["dies"]), threads=1, worker_id="schema")
    seen: dict[tuple[str, str], int] = {}

    def check(method: str, route: str, r, model) -> dict:
        assert r.status_code < 300, (route, r.status_code, r.text)
        body = r.json()
        model.model_validate(body)
        assert not _keys(body) & INTERNAL, (route, _keys(body) & INTERNAL)
        seen[(method, route)] = seen.get((method, route), 0) + 1
        return body

    check(
        "POST",
        "/v1/postings",
        client.post("/v1/postings", json=posting("m1", FEE), headers=MKT),
        marketplace.MarketSubmit,
    )
    batch = check(
        "POST",
        "/v1/postings:batch",
        client.post(
            "/v1/postings:batch",
            json={"postings": [posting("m2", CHAT), posting("dies", PLAIN), {"title": "no id"}]},
            headers=MKT,
        ),
        marketplace.MarketBatch,
    )
    worker.run_until_idle()
    review(
        client, "m1", "ALLOWED", (), ANALYST, note="checked with the employer; see the precedent"
    )
    review(client, "m2", "VIOLATING", ["§2"], ADMIN, note="second look")
    w = Worker(s, db, engine=FakeEngine(latency_ms=10), threads=1, worker_id="schema-wait")
    w.start()
    try:
        waited = client.post("/v1/postings", json=posting("m3", PLAIN) | {"wait_seconds": 10}, headers=MKT)
    finally:
        w.shutdown(5)
    assert waited.status_code == 200 and waited.json()["result"] is not None
    check("POST", "/v1/postings", waited, marketplace.MarketSubmit)
    for job in ("m1", "m2", "dies"):
        body = check(
            "GET",
            "/v1/postings/{job_id}",
            client.get(f"/v1/postings/{job}", headers=MKT),
            marketplace.MarketPosting,
        )
        assert set(body["posting"]) <= set(Posting.model_fields)
    m1 = client.get("/v1/postings/m1", headers=MKT).json()
    assert (
        m1["final_label"] == "ALLOWED" and m1["review"]["decision"] == "ALLOWED" and len(m1["reviews"]) == 1
    )
    check(
        "GET",
        "/v1/batches/{batch_id}",
        client.get(f"/v1/batches/{batch['batch_id']}", headers=MKT),
        marketplace.MarketBatchStatus,
    )
    check("GET", "/v1/me", client.get("/v1/me", headers=MKT), marketplace.MarketMe)
    assert _marketplace_routes(app) == set(seen)
