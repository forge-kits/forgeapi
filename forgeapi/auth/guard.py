from __future__ import annotations

from typing import Annotated, Any, Optional, TYPE_CHECKING
from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection
from forgeapi.exceptions import ForgeAPIAuthError
from forgeapi.logging import log

from .contracts import SessionIssuer
from .middleware import current_state

if TYPE_CHECKING:
    from .strategies.base import AuthStrategy

_log = log.channel("auth.guard")


def _user_id(user: Any) -> Any:
    return user.pk if hasattr(user, "pk") else user.id


def _where(request: HTTPConnection) -> str:
    """``GET /path`` for an HTTP request, ``WS /path`` for a WebSocket (it has no method)."""
    return f"{getattr(request, 'method', 'WS')} {request.url.path}"


class Guard:
    """Named authentication context — strategy + DB user model.

    Each guard has its own strategy (Cookie, Telegram, custom) and always
    resolves the authenticated identity to a real DB model instance.  A guard
    without ``user_model`` is a configuration error.

    The guard is the **only** layer that speaks HTTP: strategies raise
    :class:`~forgeapi.exceptions.ForgeAPIAuthError` subclasses, and
    :meth:`authenticate` translates them to 401 responses with a uniform
    shape.  Capabilities (sessions) are dispatched via the protocols
    in :mod:`forgeapi.auth.contracts`, so custom strategies that implement
    them work automatically.

    Configure in code::

        from forgeapi.auth import auth, Guard
        from forgeapi.auth.strategies import CookieStrategy

        api_guard = Guard("web", CookieStrategy(Session), user_model=User)
        auth.register("web", api_guard)

    Usage in controllers::

        from forgeapi.auth import guard

        CurrentUser  = guard("api").current_user()
        CurrentAdmin = guard("admin").current_user()

        @route.get("/me")
        async def me(self, user: CurrentUser):
            return user  # ← real User from DB, not a DTO
    """

    def __init__(
        self,
        name: str,
        strategy: AuthStrategy,
        user_model: type,
    ) -> None:
        if user_model is None:
            from forgeapi.exceptions import ForgeAPIConfigError
            raise ForgeAPIConfigError(
                f"Auth guard '{name}' has no user model.",
                hint=(
                    f'Add "model" to the guard config, e.g. '
                    f'"{name}": {{"strategy": "cookie", ..., "model": "database.models.user.User"}}, '
                    "or pass user_model= to Guard()."
                ),
            )
        self.name = name
        self._strategy = strategy
        strategy.bind(name)
        self._user_model = user_model
        # cached Annotated types — built once per guard instance
        self._current_dep: Any = None
        self._optional_dep: Any = None

    @property
    def strategy(self) -> AuthStrategy:
        """The strategy this guard authenticates with (read-only)."""
        return self._strategy

    @property
    def user_model(self) -> type:
        """The DB model authenticated users resolve to."""
        return self._user_model

    # ------------------------------------------------------------------
    # Authentication — the single domain-error → HTTP translation point
    # ------------------------------------------------------------------

    async def authenticate(self, request: HTTPConnection, *, required: bool = True) -> Any:
        """Authenticate *request* (an HTTP request or a WebSocket) and return the user.

        Semantics (uniform across all strategies):

        * credentials **absent** → ``None`` if ``required=False``, else 401;
        * credentials **present but invalid** (expired, bad signature,
          user gone from DB) → 401 always, even when ``required=False`` —
          a client sending broken credentials is a client bug and silently
          downgrading it to anonymous would mask it.
        """
        try:
            user_id = await self._strategy.authenticate(request)
        except ForgeAPIAuthError as exc:
            _log.debug(
                "Guard '%s': 401 (%s) on %s",
                self.name, exc.code, _where(request),
            )
            raise self._unauthorized(str(exc), code=exc.code)

        if user_id is None:
            if not required:
                return None
            _log.debug(
                "Guard '%s': 401 — no credentials on %s",
                self.name, _where(request),
            )
            raise self._unauthorized("Not authenticated", code="missing_credentials")

        db_user = await self._user_model.get_or_none(pk=user_id)
        if db_user is None:
            _log.debug(
                "Guard '%s': token valid but user id=%s not in DB",
                self.name, user_id,
            )
            raise self._unauthorized("User not found.", code="user_not_found")

        _log.debug("Guard '%s': authenticated user id=%s", self.name, user_id)
        return db_user

    # ------------------------------------------------------------------
    # FastAPI dependencies
    # ------------------------------------------------------------------

    def current_user(self) -> Any:
        """Return an ``Annotated`` dependency — required authenticated user.

        Raises HTTP 401 if no valid credentials are present.
        Returns an instance of the guard's DB user model.

        Example::

            CurrentUser = guard("api").current_user()

            @route.get("/profile")
            async def profile(self, user: CurrentUser):
                return user
        """
        if self._current_dep is None:
            self._current_dep = self._build_dep(required=True)
        return self._current_dep

    def optional_user(self) -> Any:
        """Return an ``Annotated`` dependency — optional authenticated user.

        Returns ``None`` when credentials are absent.  Present-but-invalid
        credentials still raise 401 (see :meth:`authenticate`).

        Example::

            OptionalUser = guard("api").optional_user()

            @route.get("/feed")
            async def feed(self, user: OptionalUser):
                if user:
                    return await personalised_feed(user.id)
                return await public_feed()
        """
        if self._optional_dep is None:
            self._optional_dep = self._build_dep(required=False)
        return self._optional_dep

    # ------------------------------------------------------------------
    # Login / logout — dispatched via the SessionIssuer capability
    # ------------------------------------------------------------------

    async def login(self, user: Any) -> None:
        """Log *user* in: start a session and set its cookie on the response.

        Works inside a request, no ``response`` needed::

            await guard("web").login(user)
        """
        issuer = self._issuer("login")
        state = current_state()
        state.queue(await issuer.login(state.request, _user_id(user)))

    async def logout(self) -> None:
        """Log the current request out: end its session and remove the cookie."""
        issuer = self._issuer("logout")
        state = current_state()
        state.queue(await issuer.logout(state.request))

    async def logout_others(self, user: Any) -> int:
        """End every session of *user* except the current one (after a password change).  Returns how many."""
        return await self._issuer("logout_others").logout_others(current_state().request, _user_id(user))

    def _issuer(self, operation: str) -> SessionIssuer:
        if not isinstance(self._strategy, SessionIssuer):
            raise NotImplementedError(
                f"{operation}() is not supported for {type(self._strategy).__name__} — "
                "the strategy does not implement SessionIssuer."
            )
        return self._strategy

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _unauthorized(self, detail: str, *, code: str) -> HTTPException:
        headers = {}
        if self._strategy.challenge:
            headers["WWW-Authenticate"] = f'{self._strategy.challenge} error="{code}"'
        return HTTPException(status_code=401, detail=detail, headers=headers or None)

    def _build_dep(self, *, required: bool) -> Any:
        _guard = self

        async def _resolve(request: HTTPConnection):
            return await _guard.authenticate(request, required=required)

        model = self._user_model

        if required:
            return Annotated[model, Depends(_resolve)]
        return Annotated[Optional[model], Depends(_resolve)]
