"""Authentication and role checks for every ``/api`` route.

``AUTH_MODE`` selects one of two modes:

- ``oidc`` (default): a bearer token from an OpenID Connect provider. Identity, tenant and role come only
  from the validated token.
- ``demo``: no login, for local use. The request must come from this computer.

The authenticated tenant selects the :class:`ApplicationState` that the request can reach.
"""

import ipaddress
from typing import Any, Collection, Optional
from urllib.parse import urlsplit

import jwt
from fastapi import Depends, HTTPException, Request
from jwt.exceptions import PyJWKClientConnectionError
from pydantic import BaseModel

from retail_intel.core.config import AppSettings, AuthMode
from retail_intel.core.logging import get_logger
from retail_intel.domain.recommendations import APPROVER_ROLES, REVIEWER_ROLES

logger = get_logger("api.auth")

# Highest privilege first. A caller with several roles acts with the first one in this list.
ROLES = ("admin", "pricing_manager", "category_manager", "analyst", "viewer")
# Asymmetric algorithms only. "none" and the shared-secret HS* family are never accepted.
TOKEN_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384"]
# A proxy adds these headers. Demo mode refuses them because the real caller can then be anywhere.
PROXY_HEADERS = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-real-ip")


class Principal(BaseModel):
    subject: str
    tenant_id: str
    role: str


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"})


class OidcAuthenticator:
    """Validates a bearer token: signature (provider JWKS), issuer, audience, expiry and subject."""

    def __init__(self, cfg: AppSettings):
        self.issuer = cfg.oidc_issuer
        self.audience = cfg.oidc_audience
        self.tenant_claim = cfg.oidc_tenant_claim
        self.roles_claim = cfg.oidc_roles_claim
        self.role_map = cfg.oidc_role_map
        self.keys = jwt.PyJWKClient(cfg.oidc_jwks_url, timeout=10)

    def __call__(self, request: Request) -> Principal:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _unauthorized("A bearer token is required")
        try:
            claims = jwt.decode(
                token,
                self.keys.get_signing_key_from_jwt(token).key,
                algorithms=TOKEN_ALGORITHMS,
                audience=self.audience,
                issuer=self.issuer,
                leeway=30,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except PyJWKClientConnectionError:
            logger.error("Identity provider keys are not reachable")
            raise HTTPException(status_code=503, detail="The identity provider is not reachable")
        except jwt.PyJWTError as exc:
            logger.warning("Bearer token rejected", reason=type(exc).__name__)
            raise _unauthorized("Invalid or expired token")

        subject, tenant_id = claims["sub"], claims.get(self.tenant_claim)
        if not subject or not isinstance(tenant_id, str):
            raise HTTPException(status_code=403, detail="The token has no subject or tenant")
        return Principal(subject=subject, tenant_id=tenant_id, role=self._role(claims.get(self.roles_claim)))

    def _role(self, claim: Any) -> str:
        values = claim.split() if isinstance(claim, str) else claim if isinstance(claim, list) else []
        values = [v for v in values if isinstance(v, str)]
        # With a role map, only mapped provider values count. Without one, the values are the role names.
        granted = {self.role_map.get(v) for v in values} if self.role_map else set(values)
        role = next((r for r in ROLES if r in granted), None)
        if role is None:
            raise HTTPException(status_code=403, detail="The token grants no role in this application")
        return role


def _is_this_computer(host: Optional[str]) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


class DemoAuthenticator:
    """No login. Accepts a request only when each part of it points to this computer."""

    def __init__(self, tenant_id: str):
        self.principal = Principal(subject="demo-user", tenant_id=tenant_id, role="admin")

    def __call__(self, request: Request) -> Principal:
        origin = request.headers.get("origin")
        local = (
            request.client is not None
            and _is_this_computer(request.client.host)
            and _is_this_computer(request.url.hostname)  # Host header: stops DNS rebinding
            and (origin is None or _is_this_computer(urlsplit(origin).hostname))  # stops cross-site requests
            and request.headers.get("sec-fetch-site") != "cross-site"  # same, for requests without an Origin
            and not any(h in request.headers for h in PROXY_HEADERS)
        )
        if not local:
            raise HTTPException(status_code=403, detail="Demo mode serves only requests from this computer")
        return self.principal


def build_authenticator(cfg: AppSettings):
    """Returns the authenticator for the settings. Raises, so that startup fails, when login is not configured."""
    if cfg.auth_mode == AuthMode.DEMO:
        if cfg.app_env.lower() == "production":
            raise RuntimeError("AUTH_MODE=demo is not allowed when APP_ENV=production")
        logger.warning("Demo mode: no login. Only requests from this computer are served")
        return DemoAuthenticator(cfg.tenant_id)
    missing = [n.upper() for n in ("oidc_issuer", "oidc_audience", "oidc_jwks_url") if not getattr(cfg, n)]
    if missing:
        raise RuntimeError(
            f"Authentication is not configured. Set {', '.join(missing)}, "
            "or set AUTH_MODE=demo for use on this computer only."
        )
    if not cfg.oidc_jwks_url.startswith("https://"):
        raise RuntimeError("OIDC_JWKS_URL must start with https://")
    return OidcAuthenticator(cfg)


def authenticate(request: Request) -> Principal:
    """Identifies the caller and binds the request to the caller's tenant state."""
    principal = request.app.state.authenticator(request)
    tenant_state = request.app.state.tenants.get(principal.tenant_id)
    if tenant_state is None:
        raise HTTPException(status_code=403, detail="This deployment does not serve the tenant of this token")
    request.state.app_state = tenant_state
    return principal


def require(roles: Collection[str]):
    """Builds a route dependency that admits only the given roles."""

    def check(principal: Principal = Depends(authenticate)) -> Principal:
        if principal.role not in roles:
            raise HTTPException(status_code=403, detail=f"Role '{principal.role}' is not allowed to do this")
        return principal

    check.allowed_roles = frozenset(roles)  # the tests read this to check that each route has a rule
    return check


can_read = require(ROLES)
can_analyze = require(REVIEWER_ROLES)
can_approve = require(APPROVER_ROLES)
can_administer = require({"admin"})
