"""API keys come from the environment as API_KEY__<TENANT>__<ROLE>=<secret>.

The key alone decides the tenant. Callers never send a tenant ID, so there is
nothing to tamper with.
"""

import hashlib
import hmac
import os
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBearer

# Only adds the Authorize button to /docs. The check itself is in allow().
docs_button = HTTPBearer(auto_error=False, description="An API key")
ROLES = {"admin", "care_manager", "agent"}


@dataclass(frozen=True)
class Caller:
    tenant: str
    role: str


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _keys() -> list[tuple[bytes, Caller]]:
    found = []
    for name, secret in os.environ.items():
        parts = name.split("__")
        if parts[0] == "API_KEY" and len(parts) == 3 and secret:
            tenant, role = parts[1].lower(), parts[2].lower()
            if role in ROLES:
                found.append((_digest(secret), Caller(tenant, role)))
    return found


def allow(*roles: str):
    """Dependency: a valid key whose role is one of `roles`."""

    def check(request: Request, _=Depends(docs_button)) -> Caller:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        given = _digest(token.strip())
        caller = None
        for digest, candidate in _keys():
            if hmac.compare_digest(digest, given):
                caller = candidate
        if scheme.lower() != "bearer" or caller is None:
            raise HTTPException(401, "missing or invalid API key", {"WWW-Authenticate": "Bearer"})
        request.state.tenant, request.state.role = caller.tenant, caller.role
        if caller.role not in roles:
            raise HTTPException(403, "this key's role can't do that")
        return caller

    return check
