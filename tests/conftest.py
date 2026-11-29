"""Shared test fixtures for Retail Competitor Intelligence Platform."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from retail_intel.api.main import app
from retail_intel.core.config import AuthMode, settings

ISSUER = "https://idp.example.test/"
AUDIENCE = "retail-intel"


@pytest.fixture(autouse=True)
def no_real_model(request, monkeypatch):
    """A key in the developer's environment must not make ordinary tests call (and pay for) a real model."""
    if "live_model" not in request.keywords:
        monkeypatch.setattr(settings, "gemini_api_key", None)


@pytest.fixture(scope="session")
def base_data_dir():
    return Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="session")
def sample_internal_items(base_data_dir):
    with open(base_data_dir / "internal_catalog.json", "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="session")
def sample_competitor_items(base_data_dir):
    with open(base_data_dir / "competitor_catalog.json", "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture
def test_client(monkeypatch):
    """Demo mode: no token, and the request comes from this computer."""
    monkeypatch.setattr(settings, "auth_mode", AuthMode.DEMO)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        yield client


@pytest.fixture(scope="session")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def make_token(signing_key):
    def make(role="admin", tenant="demo", key=None, algorithm="RS256", drop=(), **claims):
        payload = {
            "sub": f"user-{role}",
            "iss": ISSUER,
            "aud": AUDIENCE,
            "exp": int(time.time()) + 300,
            "tenant_id": tenant,
            "roles": [role],
            **claims,
        }
        for name in drop:
            del payload[name]
        return jwt.encode(payload, signing_key if key is None else key, algorithm=algorithm, headers={"kid": "test"})

    return make


@pytest.fixture
def bearer(make_token):
    return lambda role="admin", tenant="demo": {"Authorization": f"Bearer {make_token(role, tenant)}"}


@pytest.fixture
def oidc_client(monkeypatch, signing_key):
    """OIDC mode with the tenants "demo" and "acme". The test key replaces the provider's key lookup."""
    for name, value in {
        "auth_mode": AuthMode.OIDC,
        "oidc_issuer": ISSUER,
        "oidc_audience": AUDIENCE,
        "oidc_jwks_url": ISSUER + "jwks.json",
        "additional_tenant_ids": "acme",
    }.items():
        monkeypatch.setattr(settings, name, value)
    public_key = SimpleNamespace(key=signing_key.public_key())
    with TestClient(app) as client:
        app.state.authenticator.keys = SimpleNamespace(get_signing_key_from_jwt=lambda token: public_key)
        yield client
