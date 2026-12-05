from forgeapi.foundation import Provider
from forgeapi.logging import log

from .settings import PATH, devtools_enabled

_log = log.channel("devtools")


class DevtoolsProvider(Provider):
    """The dev dashboard at ``/dev``: requests with timings and SQL, routes, models.

    ``Core`` adds it only when ``"debug": True`` **and** the server was started by
    ``forgeapi runserver``.  The provider checks the same condition again, so adding it by hand
    to ``"providers"`` cannot switch the dashboard on in production.
    """

    def register(self) -> None:
        if not devtools_enabled(self.config):
            return
        from .hooks import install_broadcast_hook, install_cache_hook, install_log_hook, install_mail_hook
        from .middleware import DevtoolsMiddleware

        self.app.add_middleware(DevtoolsMiddleware)
        install_log_hook()
        install_broadcast_hook()
        install_cache_hook()
        install_mail_hook()

    def boot(self) -> None:
        if not devtools_enabled(self.config):
            return
        from .router import build_router

        self.app.include_router(build_router())
        _log.info("Dev dashboard at %s (this machine only)", PATH)
