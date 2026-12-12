from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
import jwt
from fastapi import HTTPException, Request

from labeler.app.settings import ROLES, OidcSettings, Principal, Settings

log = logging.getLogger("labeler.auth")

ROLE_GRANTS: dict[str, set[str]] = {
    "marketplace": {"submit", "read_results"},
    "analyst": {"read_results", "read", "review"},
    "policy_admin": {"submit", "read_results", "read", "review", "policy_write"},
}
ROLE_ORDER = ("policy_admin", "analyst", "marketplace")
ALGORITHM = "RS256"

LOCAL = Principal("local", "policy_admin", roles=("policy_admin",))
ACTOR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")


class AuthError(Exception):
    def __init__(self, status: int, message: str, error: str = "invalid_token"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.error = error

    def http(self) -> HTTPException:
        if self.status != 401:
            return HTTPException(self.status, self.message)
        challenge = 'Bearer realm="docket"'
        if self.error:
            desc = re.sub(r"[^\x20-\x7e]", "?", self.message).replace('"', "'").replace("\\", "/")[:200]
            challenge += f', error="{self.error}", error_description="{desc}"'
        return HTTPException(401, self.message, headers={"WWW-Authenticate": challenge})


class Jwks:
    def __init__(self, url: str, *, ttl: float = 300.0, min_refresh: float = 10.0, timeout: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self.url = url
        self.ttl = ttl
        self.min_refresh = min_refresh
        self.timeout = timeout
        self.clock = clock
        self.keys: dict[str, jwt.PyJWK] = {}
        self.fetched_at: float | None = None
        self.tried_at: float | None = None
        self.fetches = 0
        self._lock = threading.Lock()

    def _fetch(self) -> None:
        self.tried_at = self.clock()
        try:
            res = httpx.get(self.url, timeout=self.timeout, headers={"Accept": "application/json"})
            res.raise_for_status()
            doc = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("JWKS fetch from %s failed (%s); keeping %d cached keys", self.url, type(exc).__name__, len(self.keys))
            raise AuthError(503, "the identity provider's signing keys cannot be fetched; retry shortly", error="") from exc
        keys: dict[str, jwt.PyJWK] = {}
        for raw in doc.get("keys", []) if isinstance(doc, dict) else []:
            if raw.get("kty") != "RSA" or raw.get("use", "sig") != "sig" or raw.get("alg", ALGORITHM) != ALGORITHM or not raw.get("kid"):
                continue
            try:
                keys[raw["kid"]] = jwt.PyJWK(raw, algorithm=ALGORITHM)
            except jwt.PyJWKError as exc:
                log.warning("JWKS key %s skipped: %s", raw.get("kid"), exc)
        self.keys = keys
        self.fetched_at = self.tried_at
        self.fetches += 1
        log.info("JWKS: %d signing keys from %s", len(keys), self.url)

    def key(self, kid: str) -> jwt.PyJWK:
        with self._lock:
            now = self.clock()
            stale = self.fetched_at is None or now - self.fetched_at >= self.ttl
            due = self.tried_at is None or now - self.tried_at >= self.min_refresh
            if (stale or kid not in self.keys) and due:
                try:
                    self._fetch()
                except AuthError:
                    if kid not in self.keys:
                        raise
            if kid in self.keys:
                return self.keys[kid]
            if self.fetched_at is None:
                raise AuthError(503, "the identity provider's signing keys cannot be fetched; retry shortly", error="")
            raise AuthError(401, f"the token is signed by an unknown key ({kid})")


def _audience(claims: dict[str, Any]) -> list[str]:
    aud = claims.get("aud")
    return [aud] if isinstance(aud, str) else list(aud or [])


class TokenVerifier:
    def __init__(self, oidc: OidcSettings, jwks: Jwks | None = None):
        self.oidc = oidc
        self.jwks = jwks or Jwks(oidc.certs_url, ttl=oidc.jwks_ttl_seconds, min_refresh=oidc.jwks_min_refresh_seconds,
                                 timeout=oidc.jwks_timeout_seconds)

    def claims(self, token: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError:
            raise AuthError(401, "the bearer token is not a JWT") from None
        if header.get("alg") != ALGORITHM:
            raise AuthError(401, f"token algorithm {header.get('alg')!r} is not accepted (RS256 only)")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AuthError(401, "the token names no signing key (kid)")
        key = self.jwks.key(kid)
        o = self.oidc
        try:
            claims = jwt.decode(
                token, key, algorithms=[ALGORITHM], issuer=o.issuer, audience=o.audience or None, leeway=o.leeway_seconds,
                options={"require": ["exp", "iat", "iss", "sub"], "verify_aud": bool(o.audience)},
            )
        except jwt.ExpiredSignatureError:
            raise AuthError(401, "the token has expired") from None
        except jwt.ImmatureSignatureError:
            raise AuthError(401, "the token is not valid yet") from None
        except jwt.InvalidIssuerError:
            raise AuthError(401, f"the token was not issued by {o.issuer}") from None
        except jwt.InvalidAudienceError:
            raise AuthError(401, f"the token is not meant for this API (audience {o.audience})") from None
        except jwt.InvalidSignatureError:
            raise AuthError(401, "the token signature does not verify") from None
        except jwt.MissingRequiredClaimError as exc:
            raise AuthError(401, f"the token has no {exc.claim} claim") from None
        except jwt.InvalidTokenError as exc:
            raise AuthError(401, f"invalid token ({type(exc).__name__})") from None
        if o.clients and claims.get("azp") not in o.clients:
            raise AuthError(401, f"the token was issued to client {claims.get('azp')!r}, which may not call this API")
        if claims.get("typ", "Bearer") != "Bearer":
            raise AuthError(401, f"a {claims.get('typ')} token is not an access token")
        return claims

    def principal(self, token: str) -> Principal:
        claims = self.claims(token)
        name = claims.get("preferred_username")
        if not isinstance(name, str) or not name.strip():
            raise AuthError(401, "the token has no preferred_username")
        realm = claims.get("realm_access")
        raw_roles = realm.get("roles", []) if isinstance(realm, dict) else []
        roles = tuple(r for r in ROLES if r in raw_roles)
        role = next((r for r in ROLE_ORDER if r in roles), "")
        return Principal(name.strip(), role, str(claims.get("azp") or ""), _num(claims.get("nbf")), _num(claims.get("exp")), roles)


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) else None


def verifier(request: Request, settings: Settings) -> TokenVerifier:
    v = getattr(request.app.state, "verifier", None)
    if v is None:
        v = request.app.state.verifier = TokenVerifier(settings.oidc)
    return v


def authenticate(request: Request, settings: Settings) -> Principal:
    if not settings.auth:
        return LOCAL
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError(401, "sign in: send a Keycloak access token as Authorization: Bearer <token>", error="").http()
    try:
        return verifier(request, settings).principal(token.strip())
    except AuthError as exc:
        raise exc.http() from None


def grants(who: Principal) -> set[str]:
    out: set[str] = set()
    for r in who.roles or (who.role,):
        out |= ROLE_GRANTS.get(r, set())
    return out


def can(who: Principal, permission: str) -> bool:
    return permission in grants(who)


def require(permission: str) -> Callable[[Request], Principal]:
    def dep(request: Request) -> Principal:
        settings: Settings = request.app.state.settings
        principal = authenticate(request, settings)
        if not can(principal, permission):
            who = ", ".join(principal.roles) or "no role of this API"
            raise HTTPException(403, f"{principal.name} ({who}) may not {permission.replace('_', ' ')}",
                                headers={"WWW-Authenticate": 'Bearer realm="docket", error="insufficient_scope"'})
        request.state.principal = principal
        return principal

    dep.__name__ = f"require_{permission}"
    return dep
