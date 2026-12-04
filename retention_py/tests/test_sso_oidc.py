"""Single sign-on, part 1: the OpenID Connect core (no database).

ID tokens are checked for signature (the provider's published keys), issuer, audience,
expiry and nonce, and turned into an Identity that says whether the provider vouches for
the email address."""
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core import oidc

TID = "72f988bf-86f1-41af-91ab-2d7cd011db47"
CONSUMER_TID = "9188040d-6c67-4c5b-b112-36a304b66dad"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJwks:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": self.key.public_key()})()


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setenv("SSO_GOOGLE_CLIENT_ID", "google-client")
    monkeypatch.setenv("SSO_GOOGLE_CLIENT_SECRET", "google-secret")
    monkeypatch.setenv("SSO_MICROSOFT_CLIENT_ID", "ms-client")
    monkeypatch.setenv("SSO_MICROSOFT_CLIENT_SECRET", "ms-secret")


def _token(claims, key=KEY, alg="RS256"):
    return jwt.encode(claims, key, algorithm=alg)


def _google(**over):
    now = int(time.time())
    return {"iss": "https://accounts.google.com", "aud": "google-client", "sub": "1234567890",
            "email": "Ada@Acme.ng", "email_verified": True, "name": "Ada Obi", "nonce": "n1",
            "iat": now, "exp": now + 300, **over}


def _microsoft(**over):
    now = int(time.time())
    return {"iss": f"https://login.microsoftonline.com/{TID}/v2.0", "aud": "ms-client", "tid": TID,
            "oid": "00000000-0000-0000-0000-0000000000aa", "preferred_username": "Ada@Acme.ng",
            "name": "Ada Obi", "nonce": "n1", "iat": now, "exp": now + 300, **over}


def _verify(provider, claims, key=KEY, nonce="n1", alg="RS256"):
    return oidc.verify_id_token(oidc.provider(provider), _token(claims, key, alg), nonce, jwks=FakeJwks(KEY))


def test_only_configured_providers_are_enabled(monkeypatch):
    assert [p.name for p in oidc.enabled_providers()] == ["microsoft", "google"]
    monkeypatch.delenv("SSO_GOOGLE_CLIENT_SECRET")
    assert [p.name for p in oidc.enabled_providers()] == ["microsoft"]
    assert oidc.provider("google") is None and oidc.provider("facebook") is None


def test_authorization_url_uses_pkce_state_and_nonce():
    url = oidc.authorization_url(oidc.provider("microsoft"), state="s1", nonce="n1", verifier="v" * 64,
                                 redirect_uri="https://app.test/sso/microsoft/callback", login_hint="a@b.ng")
    parts = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.netloc == "login.microsoftonline.com" and "/organizations/" in parts.path
    assert q["client_id"] == "ms-client" and q["response_type"] == "code" and q["state"] == "s1"
    assert q["nonce"] == "n1" and q["code_challenge_method"] == "S256"
    assert q["code_challenge"] == oidc.code_challenge("v" * 64) and q["login_hint"] == "a@b.ng"
    assert set(q["scope"].split()) == {"openid", "email", "profile"}


def test_google_identity():
    ident = oidc.identity_from(oidc.provider("google"), _verify("google", _google()))
    assert (ident.provider, ident.subject, ident.email, ident.email_trusted) == \
        ("google", "1234567890", "ada@acme.ng", True)


def test_google_unverified_email_is_not_trusted():
    ident = oidc.identity_from(oidc.provider("google"), _verify("google", _google(email_verified=False)))
    assert ident.email_trusted is False


def test_microsoft_identity_is_tenant_and_object_id():
    ident = oidc.identity_from(oidc.provider("microsoft"), _verify("microsoft", _microsoft()))
    assert ident.subject == f"{TID}:00000000-0000-0000-0000-0000000000aa"
    assert ident.tenant_id == TID and ident.email == "ada@acme.ng"
    assert ident.email_trusted is False  # any tenant admin can type any email


@pytest.mark.parametrize("value", [True, "1", "true"])
def test_microsoft_verified_domain_owner_is_trusted(value):
    ident = oidc.identity_from(oidc.provider("microsoft"), _verify("microsoft", _microsoft(xms_edov=value)))
    assert ident.email_trusted is True


@pytest.mark.parametrize("provider,claims,nonce", [
    ("google", _google(aud="someone-else"), "n1"),
    ("google", _google(iss="https://evil.example"), "n1"),
    ("google", _google(exp=int(time.time()) - 600, iat=int(time.time()) - 900), "n1"),
    ("google", _google(), "other-nonce"),
    ("google", _google(nonce=None), "n1"),
    ("microsoft", _microsoft(iss="https://login.microsoftonline.com/11111111-1111-1111-1111-111111111111/v2.0"), "n1"),
    ("microsoft", _microsoft(tid=CONSUMER_TID, iss=f"https://login.microsoftonline.com/{CONSUMER_TID}/v2.0"), "n1"),
    ("microsoft", _microsoft(oid=None), "n1"),
])
def test_bad_tokens_are_refused(provider, claims, nonce):
    claims = {k: v for k, v in claims.items() if v is not None}
    with pytest.raises(oidc.OIDCError):
        _verify(provider, claims, nonce=nonce)


def test_a_token_signed_with_another_key_is_refused():
    with pytest.raises(oidc.OIDCError):
        _verify("google", _google(), key=OTHER_KEY)


def test_an_hmac_signed_token_is_refused():
    with pytest.raises(oidc.OIDCError):
        oidc.verify_id_token(oidc.provider("google"), jwt.encode(_google(), "google-secret" * 3, algorithm="HS256"),
                             "n1", jwks=FakeJwks(KEY))


def test_a_token_without_email_is_refused():
    claims = _microsoft()
    del claims["preferred_username"]
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from(oidc.provider("microsoft"), _verify("microsoft", claims))
