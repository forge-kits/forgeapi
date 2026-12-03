from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI
    from forgeapi.config import KitConfig


class Provider:
    """Base class for module providers

    ``Core`` only orchestrates: it collects providers, calls ``register()``
    on all of them, then ``boot()`` on all of them.  Module wiring logic
    lives in the module's own provider, not in ``Core``.

    Phases:

    * :meth:`register` — configure the module itself: facades, singletons,
      middleware.  Must NOT import user code — other modules may not be
      registered yet.
    * :meth:`boot` — runs after every provider has registered.  Discovery
      that imports user code (controllers, listeners, policies, models)
      belongs here, so user modules see fully configured facades at
      import time.

    * :meth:`startup` / :meth:`shutdown`: async, run when the server starts and stops.  Use them for what
      must live as long as the server: a Redis client, a background worker, a connection.  Do not append
      to ``app.router.on_startup``: FastAPI ignores those handlers as soon as the app has a ``lifespan``.

    Custom provider example::

        from forgeapi.foundation import Provider

        class TenantProvider(Provider):
            def register(self) -> None:
                self.app.add_middleware(TenantMiddleware)

            def boot(self) -> None:
                load_tenants("database/models")

            async def startup(self) -> None:
                self.redis = await connect_redis()

            async def shutdown(self) -> None:
                await self.redis.aclose()
    """

    def __init__(self, app: "FastAPI", config: "KitConfig") -> None:
        self.app = app
        self.config = config

    def register(self) -> None:
        """Configure the module. Runs before any provider boots."""

    def boot(self) -> None:
        """Run after all providers are registered. User-code imports go here."""

    async def startup(self) -> None:
        """Runs when the server starts: connect to Redis, start a worker, open a client.

        ``Core`` calls the ``startup()`` of every provider in order, **then** the lifespan of your app
        (the ``lifespan=`` of ``FastAPI(...)``, if you have one), so what a provider opens here is ready
        when your lifespan runs.  It runs inside the event loop of the server.
        """

    async def shutdown(self) -> None:
        """Runs when the server stops: close what ``startup()`` opened.

        Called after the lifespan of your app has finished, in the reverse order of ``startup()``.
        An error in one ``shutdown()`` is logged and does not stop the others.  Only providers whose
        ``startup()`` completed are shut down.
        """


def import_string(dotted_path: str):
    """Import ``"app.models.User"`` → the ``User`` class.

    Raises:
        ForgeAPIConfigError: On an invalid path or failed import.
    """
    import importlib

    from forgeapi.exceptions import ForgeAPIConfigError

    module_path, _, attr = dotted_path.rpartition(".")
    if not module_path:
        raise ForgeAPIConfigError(
            f"Invalid import path '{dotted_path}'.",
            hint='Use a full dotted path, e.g. "app.models.User".',
        )
    try:
        module = importlib.import_module(module_path)
        return getattr(module, attr)
    except (ImportError, AttributeError) as exc:
        raise ForgeAPIConfigError(
            f"Cannot import '{dotted_path}': {exc}",
            hint="Check the dotted path in your config.",
        ) from exc
