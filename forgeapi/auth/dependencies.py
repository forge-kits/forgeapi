from __future__ import annotations

from typing import Annotated, Any, Optional
from fastapi import Depends
from starlette.requests import HTTPConnection


# ---------------------------------------------------------------------------
# Shorthand dependencies for single-guard applications.  Pure proxies to the
# default guard of the global ``auth`` facade — no logic of their own, so
# behaviour is always identical to guard("...").current_user().
#
# For multi-guard apps, use guard("name").current_user() instead:
#
#     from forgeapi.auth import guard
#     CurrentAdmin = guard("admin").current_user()
# ---------------------------------------------------------------------------


async def _resolve_current(request: HTTPConnection) -> Any:
    from .facade import auth
    return await auth.guard().authenticate(request, required=True)


async def _resolve_optional(request: HTTPConnection) -> Any:
    from .facade import auth
    return await auth.guard().authenticate(request, required=False)


CurrentUser = Annotated[Any, Depends(_resolve_current)]
"""Required authenticated user from the default guard — an instance of the
guard's DB user model.

Raises HTTP 401 when credentials are absent or invalid::

    from forgeapi.auth import CurrentUser

    @route.get("/me")
    async def me(self, user: CurrentUser):
        return user

For a typed result or a specific guard, use :func:`~forgeapi.auth.guard`::

    CurrentUser = guard("api").current_user()   # typed as the guard's model
"""

OptionalUser = Annotated[Optional[Any], Depends(_resolve_optional)]
"""Optional authenticated user from the default guard.

Returns ``None`` when credentials are absent.  Present-but-invalid
credentials (expired token, bad signature) still raise 401 — a client
sending broken credentials is a client bug, not an anonymous visitor::

    from forgeapi.auth import OptionalUser

    @route.get("/feed")
    async def feed(self, user: OptionalUser):
        if user:
            return await personalised_feed(user.id)
        return await public_feed()
"""
