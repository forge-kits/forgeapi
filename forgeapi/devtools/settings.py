"""When the dev dashboard exists at all.  Kept free of heavy imports: ``Core`` asks before importing the rest."""
import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from forgeapi.config import KitConfig

#: Set to ``"1"`` by ``forgeapi runserver``.  A server started any other way (``uvicorn main:app``,
#: gunicorn, a container) has no dashboard even when ``"debug": True``.
DEV_ENV = "FORGEAPI_DEV"

#: Where the dashboard lives.
PATH = "/dev"


def devtools_enabled(cfg: "KitConfig") -> bool:
    """``True`` only with ``"debug": True`` in ``config/app.py`` **and** a server started by ``forgeapi runserver``."""
    return bool(cfg.project.debug) and os.environ.get(DEV_ENV) == "1"
