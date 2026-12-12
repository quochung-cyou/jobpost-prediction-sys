from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from labeler.app.settings import OidcSettings

ISSUER = "http://keycloak.test/realms/docket"
CERTS_PATH = "/realms/docket/protocol/openid-connect/certs"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Realm:
    def __init__(self) -> None:
        self.private: dict[str, rsa.RSAPrivateKey] = {}
        self.kid = self.add_key()
        self._enc = RSAAlgorithm.to_jwk(new_key().public_key(), as_dict=True)
        self.fetches = 0
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()

    def add_key(self, kid: str | None = None) -> str:
        kid = kid or f"test-{uuid.uuid4().hex[:12]}"
        self.private[kid] = new_key()
        return kid

    def jwks(self) -> dict[str, Any]:
        keys = []
        for kid, key in self.private.items():
            jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
            keys.append(jwk | {"kid": kid, "use": "sig", "alg": "RS256"})
        keys.append(self._enc | {"kid": "enc-key", "use": "enc", "alg": "RSA-OAEP"})
        return {"keys": keys}

    @property
    def url(self) -> str:
        with self._lock:
            if self._server is None:
                realm = self

                class Handler(BaseHTTPRequestHandler):
                    def do_GET(self) -> None:
                        if self.path != CERTS_PATH:
                            self.send_error(404)
                            return
                        realm.fetches += 1
                        body = json.dumps(realm.jwks()).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *_args: Any) -> None:
                        pass

                self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                threading.Thread(target=self._server.serve_forever, name="test-jwks", daemon=True).start()
            return f"http://127.0.0.1:{self._server.server_address[1]}{CERTS_PATH}"

    def oidc(self, **overrides: Any) -> OidcSettings:
        return replace(OidcSettings(issuer=ISSUER, jwks_url=self.url), **overrides)

    def token(self, username: str, roles: list[str] | tuple[str, ...], *, azp: str = "docket-web", aud: Any = ("docket-api", "account"),
              iss: str = ISSUER, lifetime: float = 86_400, issued: float | None = None, kid: str | None = None,
              key: rsa.RSAPrivateKey | None = None, typ: str = "Bearer", **extra: Any) -> str:
        now = time.time() if issued is None else issued
        kid = kid or self.kid
        claims: dict[str, Any] = {
            "exp": int(now + lifetime), "iat": int(now), "jti": str(uuid.uuid4()), "iss": iss,
            "aud": list(aud) if isinstance(aud, tuple) else aud, "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, username)),
            "typ": typ, "azp": azp, "scope": "openid profile", "preferred_username": username,
            "realm_access": {"roles": [*roles, "default-roles-docket"]},
        } | extra
        return jwt.encode(claims, key or self.private[kid], algorithm="RS256", headers={"kid": kid})

    def headers(self, username: str, roles: list[str] | tuple[str, ...], **kw: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(username, roles, **kw)}"}


REALM = Realm()
