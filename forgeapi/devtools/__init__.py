"""Dev dashboard served by the backend itself at ``/dev`` (only in development, see :mod:`.settings`)."""
from .settings import DEV_ENV, PATH, devtools_enabled

__all__ = ["DEV_ENV", "PATH", "devtools_enabled"]
