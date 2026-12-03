import functools
import inspect
import re
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any, ClassVar, TypeVar

from fastapi import APIRouter

F = TypeVar("F", bound=Callable[..., Any])


def _pluralize(name: str) -> str:
    if name.endswith("y") and len(name) >= 2 and name[-2] not in "aeiou":
        return name[:-1] + "ies"
    if name.endswith("s"):
        return name
    return name + "s"


class _Route:
    """Declare a controller method as a route handler.

    Supports both explicit and shorthand forms::

        @route("/", methods=["GET"])   # explicit — still works
        @route.get("/")
        @route.post("/")
        @route.put("/{id}")
        @route.delete("/{id}")
        @route.patch("/{id}")
        @route.websocket("/ws")        # or @route.ws("/ws")
    """

    def __call__(self, path: str, methods: list[str], **kwargs: Any) -> Callable[[F], F]:
        return self._mark(path, [m.upper() for m in methods], kwargs, websocket=False)

    def get(self, path: str, **kwargs: Any) -> Callable[[F], F]:    return self(path, ["GET"], **kwargs)
    def post(self, path: str, **kwargs: Any) -> Callable[[F], F]:   return self(path, ["POST"], **kwargs)
    def put(self, path: str, **kwargs: Any) -> Callable[[F], F]:    return self(path, ["PUT"], **kwargs)
    def delete(self, path: str, **kwargs: Any) -> Callable[[F], F]: return self(path, ["DELETE"], **kwargs)
    def patch(self, path: str, **kwargs: Any) -> Callable[[F], F]:  return self(path, ["PATCH"], **kwargs)

    def websocket(self, path: str, **kwargs: Any) -> Callable[[F], F]:
        return self._mark(path, None, kwargs, websocket=True)

    ws = websocket

    @staticmethod
    def _mark(
        path: str,
        methods: list[str] | None,
        kwargs: dict[str, Any],
        *,
        websocket: bool,
    ) -> Callable[[F], F]:
        def decorator(func: F) -> F:
            setattr(func, "_route", {
                "path": path,
                "methods": methods,
                "kwargs": kwargs,
                "websocket": websocket,
            })
            return func
        return decorator


route = _Route()


def _make_endpoint(ctrl_cls: "type[Controller]", method_name: str) -> Callable[..., Awaitable[Any]]:
    """Return a per-request factory so each request gets a fresh controller instance."""
    original_fn = getattr(ctrl_cls, method_name)
    sig = inspect.signature(original_fn)
    # Drop 'self' from the signature so FastAPI doesn't try to inject it
    params = list(sig.parameters.values())[1:]

    @functools.wraps(original_fn)
    async def _endpoint(**kwargs: Any) -> Any:
        return await getattr(ctrl_cls(), method_name)(**kwargs)

    setattr(_endpoint, "__signature__", sig.replace(parameters=params))
    return _endpoint


class Controller:
    """Base controller class — auto-registers @route-decorated methods.

    Subclass it, set ``prefix`` and optionally ``tags``, decorate methods
    with ``@route``.  No ``__init__`` boilerplate needed.

    ``prefix`` defaults based on the class name:
    - ``UserController``      → ``/users``
    - ``AdminUserController`` → ``/admin/users``

    Set ``schema`` to apply a default ``response_model`` to all routes
    that don't specify one explicitly (204 routes are skipped)::

        class PostController(Controller):
            schema = PostResponse
    """

    prefix: str = ""
    tags: list[str] | None = None
    guards: list[Any] | None = None
    schema: type[Any] | None = None
    web: bool = False

    router: ClassVar[APIRouter]
    _registered: ClassVar[bool]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        if "prefix" not in cls.__dict__:
            raw = cls.__name__.removesuffix("Controller")
            parts = re.findall(r'[A-Z][a-z0-9]*', raw)
            if len(parts) >= 2:
                namespace = parts[0].lower()
                resource_slug = "-".join(p.lower() for p in parts[1:])
                cls.prefix = f"/{namespace}/{_pluralize(resource_slug)}"
            else:
                name = parts[0].lower() if parts else raw.lower()
                cls.prefix = f"/{_pluralize(name)}"

        # Always create fresh lists so subclasses never share the base-class defaults
        if "tags" not in cls.__dict__ or not cls.__dict__.get("tags"):
            cls.tags = [cls.prefix.lstrip("/")]
        else:
            cls.tags = list(cls.__dict__["tags"])

        cls.guards = list(cls.__dict__.get("guards") or [])

        # Wrap guards in Depends if not already wrapped
        from fastapi import Depends
        from typing import Annotated, get_args, get_origin

        def _to_dep(g: Any) -> Any:
            if hasattr(g, "dependency"):
                return g
            if get_origin(g) is Annotated:
                for meta in get_args(g)[1:]:
                    if hasattr(meta, "dependency"):
                        return meta
            return Depends(g)

        deps = [_to_dep(g) for g in cls.guards]

        cls.router = APIRouter(
            prefix=cls.prefix,
            tags=list[str | Enum](cls.tags),  # APIRouter wants list[str | Enum], list is invariant
            dependencies=deps or None,
        )
        cls._registered = False

    def __init__(self) -> None:
        cls = self.__class__
        if cls._registered:
            return
        cls._registered = True
        for name in dir(cls):
            if name.startswith("_"):
                continue
            fn = getattr(cls, name)
            if callable(fn) and hasattr(fn, "_route"):
                meta = getattr(fn, "_route")
                kwargs = dict(meta["kwargs"])

                if meta.get("websocket"):
                    cls.router.add_api_websocket_route(
                        meta["path"],
                        _make_endpoint(cls, name),
                        **kwargs,
                    )
                    continue

                # inject controller schema as response_model when not set explicitly
                # skip 204 No Content routes — they have no body
                if (
                    cls.schema is not None
                    and "response_model" not in kwargs
                    and kwargs.get("status_code") != 204
                ):
                    kwargs["response_model"] = cls.schema
                cls.router.add_api_route(
                    meta["path"],
                    _make_endpoint(cls, name),
                    methods=meta["methods"],
                    **kwargs,
                )
