"""SSO must only hand tokens to our own frontend; an MFA recovery code works once."""
from urllib.parse import urlsplit

import pytest

from app.core.config import settings
from app.core.mfa import hash_recovery_code
from app.core.security import get_password_hash
from app.models.sso import SSOProvider
from app.models.user import MFAMethod, User


@pytest.fixture
def sso_provider(db, monkeypatch):
    provider = SSOProvider(
        name="IdP", provider_type="oidc", is_active=True, client_id="c",
        authorization_url="https://idp.example/authorize", token_url="https://idp.example/token",
        userinfo_url="https://idp.example/userinfo",
    )
    db.add_all([provider, User(email="victim@test.com", hashed_password=get_password_hash("Test@12345"), is_active=True)])
    db.commit()

    async def fake_exchange(*_args):
        return {"email": "victim@test.com"}

    monkeypatch.setattr("app.api.v1.sso.exchange_oidc_code", fake_exchange)
    return provider


def _sign_in(client, provider, next_path):
    start = client.get(f"/api/v1/auth/sso/initiate/{provider.id}", params={"next": next_path}, follow_redirects=False)
    state = dict(p.split("=", 1) for p in urlsplit(start.headers["location"]).query.split("&"))["state"]
    done = client.get(
        f"/api/v1/auth/sso/callback/oidc/{provider.id}", params={"code": "x", "state": state}, follow_redirects=False
    )
    return urlsplit(done.headers["location"])


@pytest.mark.parametrize("next_path", ["@evil.example/x", ".evil.example/x", "//evil.example", "https://evil.example", "/\\evil.example"])
def test_sso_never_sends_tokens_to_another_site(client, sso_provider, next_path):
    target = _sign_in(client, sso_provider, next_path)
    assert target.netloc == urlsplit(settings.FRONTEND_PUBLIC_URL).netloc
    assert "access_token=" in target.query


def test_sso_returns_to_the_requested_page(client, sso_provider):
    assert _sign_in(client, sso_provider, "/leave").path == "/leave"


def test_recovery_code_works_only_once(client, db):
    user = User(email="mfa@test.com", hashed_password=get_password_hash("Test@12345"), is_active=True, mfa_enabled=True)
    db.add(user)
    db.flush()
    db.add(MFAMethod(
        user_id=user.id, method_type="TOTP", is_verified=True, is_active=True, secret="x",
        recovery_codes_json=[{"hash": hash_recovery_code("CODE-1"), "used": False}],
    ))
    db.commit()

    def use_code():
        db.expire_all()
        login = client.post("/api/v1/auth/login", json={"email": "mfa@test.com", "password": "Test@12345"})
        return client.post("/api/v1/auth/mfa/verify", json={
            "mfa_token": login.json()["mfa_token"], "method": "recovery", "code": "CODE-1",
        }).status_code

    assert use_code() == 200
    assert use_code() == 401
