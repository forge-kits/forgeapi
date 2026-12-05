from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


class ProjectConfig(BaseModel):
    name: str = "my-app"
    version: str = "0.1.0"
    description: str = ""
    #: URL prefix for every auto-discovered controller route and ``Core.include_router``.
    api_prefix: str = "/api/v1"
    #: Verbose forgeapi logging, and the dev dashboard at /dev when the server is started by `forgeapi runserver`.
    #: Set via env: ``"debug": env("APP_DEBUG", False)``.
    #: Never enable in production.
    debug: bool = False
    #: Extra Provider classes to run after the built-in ones —
    providers: list[Any] = []
    #: IANA timezone the scheduler runs in, e.g. ``env("APP_TIMEZONE", "Europe/Sofia")``.
    #: ``None`` (default) keeps the server's local time.
    timezone: str | None = None

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str | None) -> str | None:
        if value:
            import zoneinfo

            try:
                zoneinfo.ZoneInfo(value)
            except Exception:
                raise ValueError(f"unknown timezone '{value}' (use an IANA name like 'Europe/Sofia')")
        return value or None


class HttpConfig(BaseModel):
    """The ``"http"`` section of ``config/app.py`` — global middleware stack.

    ::

        "http": {
            "cors": ["*"],       # True → all origins; list → specific; False → off
            "cors_allow_credentials": False,   # cookies across origins, needs explicit origins
            "rate_limit": 60,    # req/min per IP; True → 60; False → off
            "request_id": True,  # inject X-Request-ID header
            "access_log": True,  # log method/path/status/duration per request
            "middleware": [],    # custom classes or (cls, kwargs) tuples
        },
    """

    cors: bool | list[str] = False
    cors_allow_credentials: bool = False
    rate_limit: bool | int = False
    request_id: bool = False
    access_log: bool = True
    middleware: list[Any] = []


class AuthConfig(BaseModel):
    """The ``"auth"`` section of ``config/app.py`` — named guards::

        "auth": {
            "default": "api",
            "guards": {
                "api":   {"strategy": "cookie",
                          "model": "database.models.user.User"},
                "admin": {"strategy": "cookie", "cookie_name": "admin_session",
                          "model": "database.models.admin.Admin"},
            },
        },

    Guard dict keys: ``strategy`` (cookie | telegram | custom name
    registered via ``auth.extend()``), required ``model`` (dotted path to the
    user model), plus the strategy's ``from_config`` keys.
    """

    default: str = "api"
    guards: dict[str, dict] = {}


class PaginationConfig(BaseModel):
    default_limit: int = Field(default=20, ge=1, description="Default page size (must be >= 1)")
    max_limit: int = Field(default=100, ge=1, description="Maximum allowed page size (must be >= 1)")

    @model_validator(mode="after")
    def check_limits_order(self) -> "PaginationConfig":
        if self.default_limit > self.max_limit:
            raise ValueError(
                f"default_limit ({self.default_limit}) must not exceed "
                f"max_limit ({self.max_limit}). Check the pagination config section."
            )
        return self


class DatabaseConfig(BaseModel):
    """The ``database`` config section (``config/database.py``).

    The file only needs to define the ``TORTOISE_ORM`` dict (connections,
    apps, migrations) — the loader derives the dotted import path the
    tortoise CLI needs from the file location (``config/`` is a namespace
    package, so the path is importable)::

        TORTOISE_ORM = {"connections": {...}, "apps": {...}}

    An explicit ``config`` dict is only needed when the ORM dict lives
    somewhere else::

        config = {"tortoise_orm": "app.settings.TORTOISE_ORM"}
    """

    tortoise_orm: str = "config.database.TORTOISE_ORM"


class CacheConfig(BaseModel):
    driver: str = "database"   # "database" | "redis"
    prefix: str = ""
    ttl: int | None = None
    redis_url: str = "redis://localhost:6379/0"


class StorageConfig(BaseModel):
    """The ``"storage"`` section of ``config/app.py``::

        "storage": {
            "driver": "local",        # "local" | "s3"
            "root": "storage/app",    # local: filesystem root
            "base_url": "/storage",   # local: public URL prefix
            # S3 / MinIO / Cloudflare R2:
            # "bucket": "my-bucket",
            # "region": "us-east-1",
            # "access_key": env("AWS_ACCESS_KEY_ID"),
            # "secret_key": env("AWS_SECRET_ACCESS_KEY"),
            # "endpoint_url": "",     # MinIO: "http://localhost:9000"
            # "acl": "",
        },
    """

    driver: str = "local"
    root: str = "storage/app"
    base_url: str = "/storage"
    bucket: str = ""
    region: str = "us-east-1"
    access_key: str = ""
    secret_key: str = ""
    endpoint_url: str = ""
    acl: str = ""


class BroadcastConfig(BaseModel):
    """The ``"broadcast"`` section of ``config/app.py``::

        "broadcast": {
            "driver": "redis",
            "driver_options": {
                "url": "redis://localhost:6379",
                "namespace": "myapp",
                "mode": "pubsub",       # "pubsub" | "stream"
                # stream only:
                # "maxlen": 1000,
                # "group": "backend",
                # "consumer": "worker-1",
            },
        },
    """

    driver: str = "redis"
    driver_options: dict = {}


class SchedulerConfig(BaseModel):
    """The ``"scheduler"`` section of ``config/app.py``::

        "scheduler": {
            "schedule": "schedule.py",  # path to the schedule definition file
        },
    """

    schedule: str = "schedule.py"


class QueueConfig(BaseModel):
    """The ``"queue"`` section of ``config/app.py``::

        "queue": {
            "queue": "default",  # default queue name for the worker
            "retry_after": 300,  # seconds before a reserved (stuck) job is picked up again
        },
    """

    queue: str = "default"
    #: A job reserved longer than this is treated as stuck (worker died) and re-queued.
    #: Must be longer than your slowest job, or it may run twice.
    retry_after: int = 300


class SmtpConfig(BaseModel):
    host: str = "localhost"
    port: int = 587
    username: str = ""
    password: str = ""
    encryption: Literal["starttls", "ssl"] | None = "starttls"
    timeout: float = 30


class MailConfig(BaseModel):
    """The ``"mail"`` section of ``config/app.py``::

        "mail": {
            "driver": "log",                        # "log" | "smtp"
            "from_address": "noreply@example.com",
            "from_name": "My App",
            "templates": "app/templates/mail",      # Jinja2 templates directory
            "smtp": {
                "host": "smtp.example.com",
                "port": 587,
                "username": env("MAIL_USERNAME"),
                "password": env("MAIL_PASSWORD"),
                "encryption": "starttls",           # "starttls" | "ssl" | None
            },
        },
    """

    driver: str = "log"
    from_address: str = ""
    from_name: str = ""
    templates: str = "app/templates/mail"
    smtp: SmtpConfig = SmtpConfig()


class KitConfig(BaseModel):
    """Validated application config.

    Known sections are typed models; unknown sections (e.g. a custom
    a custom ``"services"`` key of ``config/app.py``) are kept as raw dicts and reachable via
    :meth:`get`.
    """

    model_config = ConfigDict(extra="allow")

    project: ProjectConfig = ProjectConfig()
    http: HttpConfig = HttpConfig()
    auth: AuthConfig = AuthConfig()
    pagination: PaginationConfig = PaginationConfig()
    database: DatabaseConfig = DatabaseConfig()
    cache: CacheConfig = CacheConfig()
    storage: StorageConfig = StorageConfig()
    broadcast: BroadcastConfig = BroadcastConfig()
    scheduler: SchedulerConfig = SchedulerConfig()
    queue: QueueConfig = QueueConfig()
    mail: MailConfig = MailConfig()

    # section names the user actually provided (vs. pure defaults) —
    # feature enablement is decided by presence, e.g. auth boots only
    # when an "auth" section exists in the project config.
    _provided: set = PrivateAttr(default_factory=set)

    def provided(self, section: str) -> bool:
        """``True`` when *section* came from the user's config, not defaults."""
        return section in self._provided

    def get(self, key: str, default: Any = None) -> Any:
        """Dot-notation access

        Works for typed sections and custom ones alike::

            cfg.get("auth.guards.api.strategy")
            cfg.get("services.stripe.key", default="")
        """
        node: Any = self
        parts = key.split(".")
        # project settings sit at the top level of config/app.py, so "name" means "project.name"
        if (
            parts[0] not in type(self).model_fields
            and not (self.model_extra and parts[0] in self.model_extra)
            and parts[0] in ProjectConfig.model_fields
        ):
            parts.insert(0, "project")
        for part in parts:
            if isinstance(node, BaseModel):
                if part in type(node).model_fields:
                    node = getattr(node, part)
                elif node.model_extra and part in node.model_extra:
                    node = node.model_extra[part]
                else:
                    return default
            elif isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return default
        return node
