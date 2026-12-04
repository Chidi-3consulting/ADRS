"""OpenID Connect sign-in with Microsoft Entra ID and Google (authorization code + PKCE).

SafeData registers one app with each provider; the client id and secret come from the
environment (SSO_MICROSOFT_CLIENT_ID / _SECRET, SSO_GOOGLE_CLIENT_ID / _SECRET) and a
provider without both is simply not offered.

Microsoft: the multi-tenant "organizations" endpoint (work and school accounts only). The
email in a Microsoft token is whatever the user's tenant admin typed, so it is trusted only
when Microsoft says the domain owner verified it (optional claim xms_edov); otherwise the
caller decides (for example: the organisation registered its tenant id)."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from dataclasses import dataclass
from urllib.parse import urlencode

import jwt

CONSUMER_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"  # personal Microsoft accounts
_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_LEEWAY = 60  # seconds of clock difference tolerated


class OIDCError(Exception):
    """The sign-in could not be completed; the message is safe to log, not to show."""


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    client_id: str
    client_secret: str
    authorize_endpoint: str
    token_endpoint: str
    jwks_uri: str


@dataclass(frozen=True)
class Identity:
    provider: str
    subject: str  # stable id at the provider (Microsoft: "<tenant id>:<object id>")
    email: str  # lower case
    email_trusted: bool  # the provider vouches that this person owns the address
    tenant_id: str | None = None
    name: str = ""


def is_guid(value: str) -> bool:
    return bool(_GUID.match((value or "").strip().lower()))


_SPECS = {
    "microsoft": (
        "Microsoft",
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize",
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/token",
        "https://login.microsoftonline.com/common/discovery/v2.0/keys",
    ),
    "google": (
        "Google",
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        "https://www.googleapis.com/oauth2/v3/certs",
    ),
}


def provider(name: str) -> Provider | None:
    spec = _SPECS.get(name)
    if spec is None:
        return None
    cid = os.getenv(f"SSO_{name.upper()}_CLIENT_ID", "").strip()
    secret = os.getenv(f"SSO_{name.upper()}_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        return None
    return Provider(name, spec[0], cid, secret, spec[1], spec[2], spec[3])


def enabled_providers() -> list[Provider]:
    return [p for p in (provider(n) for n in _SPECS) if p is not None]


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def authorization_url(
    p: Provider, *, state: str, nonce: str, verifier: str, redirect_uri: str, login_hint: str | None = None
) -> str:
    params = {
        "client_id": p.client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{p.authorize_endpoint}?{urlencode(params)}"


_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def _jwks(p: Provider) -> jwt.PyJWKClient:
    if p.jwks_uri not in _jwks_clients:
        _jwks_clients[p.jwks_uri] = jwt.PyJWKClient(p.jwks_uri, cache_keys=True, lifespan=3600, timeout=10)
    return _jwks_clients[p.jwks_uri]


def verify_id_token(p: Provider, token: str, nonce: str, jwks=None) -> dict:
    """Signature (provider's published RSA keys only), audience, expiry, issuer and nonce."""
    try:
        key = (jwks or _jwks(p)).get_signing_key_from_jwt(token).key
        required = ["iss", "aud", "exp", "iat"] + (["sub"] if p.name == "google" else ["tid", "oid"])
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=p.client_id, leeway=_LEEWAY, options={"require": required}
        )
    except jwt.PyJWTError as e:
        raise OIDCError(f"{p.name}: invalid ID token ({e.__class__.__name__})") from None
    if not nonce or claims.get("nonce") != nonce:
        raise OIDCError(f"{p.name}: nonce mismatch")
    if p.name == "google":
        if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
            raise OIDCError("google: unexpected issuer")
    else:
        tid = str(claims.get("tid") or "").lower()
        if not is_guid(tid) or tid == CONSUMER_TENANT:
            raise OIDCError("microsoft: personal or malformed tenant")
        if claims.get("iss") != f"https://login.microsoftonline.com/{tid}/v2.0":
            raise OIDCError("microsoft: issuer does not match tenant")
    return claims


def _truthy(value) -> bool:
    return value is True or str(value).lower() in ("1", "true")


def identity_from(p: Provider, claims: dict) -> Identity:
    name = str(claims.get("name") or "")
    if p.name == "google":
        email = str(claims.get("email") or "").strip().lower()
        if not claims.get("sub") or "@" not in email:
            raise OIDCError("google: no subject or email")
        return Identity("google", str(claims["sub"]), email, _truthy(claims.get("email_verified")), None, name)
    tid, oid = str(claims.get("tid") or "").lower(), str(claims.get("oid") or "").lower()
    email = str(claims.get("email") or claims.get("preferred_username") or "").strip().lower()
    if not oid or "@" not in email:
        raise OIDCError("microsoft: no object id or email")
    return Identity("microsoft", f"{tid}:{oid}", email, _truthy(claims.get("xms_edov")), tid, name)


def exchange_code(p: Provider, code: str, verifier: str, redirect_uri: str) -> str:
    """Code -> ID token, at the provider's token endpoint (server to server)."""
    import httpx

    try:
        resp = httpx.post(
            p.token_endpoint,
            timeout=10,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": p.client_id,
                "client_secret": p.client_secret,
                "code_verifier": verifier,
            },
        )
    except httpx.HTTPError as e:
        raise OIDCError(f"{p.name}: token endpoint unreachable ({e.__class__.__name__})") from None
    if resp.status_code != 200:
        raise OIDCError(f"{p.name}: token endpoint said {resp.status_code}")
    token = (resp.json() or {}).get("id_token")
    if not token:
        raise OIDCError(f"{p.name}: no ID token returned")
    return token


def complete(p: Provider, code: str, verifier: str, redirect_uri: str, nonce: str) -> Identity:
    """The whole callback step. Tests replace this one function."""
    return identity_from(p, verify_id_token(p, exchange_code(p, code, verifier, redirect_uri), nonce))
