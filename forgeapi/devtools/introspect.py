"""What the running application is made of: routes (grouped by controller), ORM models and the database."""
import collections.abc
import contextlib
import dataclasses
import inspect
import os
import re
import types
import typing
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from pydantic_core import PydanticUndefined

from .settings import PATH
from .store import RequestEntry

_EMPTY = inspect.Parameter.empty
RECENT = 5          # requests listed under a route


# ── helpers ───────────────────────────────────────────────────────────────────

def _type_name(tp: Any) -> str:
    """``list[app.schemas.PostResponse]`` -> ``list[PostResponse]``; ``""`` for no annotation."""
    if tp is _EMPTY or tp is None:
        return ""
    if tp is type(None):
        return "None"
    text = tp.__name__ if isinstance(tp, type) and not typing.get_args(tp) else str(tp)
    text = text.replace("typing.", "").replace("<class '", "").replace("'>", "")
    return re.sub(r"(?:[A-Za-z_]\w*\.)+(?=[A-Za-z_])", "", text)


def _shown_path(filename: str | None) -> str | None:
    """A source file path relative to the working directory when it is inside it."""
    if not filename:
        return None
    cwd = os.getcwd()
    return os.path.relpath(filename, cwd) if filename.startswith(cwd) else filename


def _first_line(doc: str | None) -> str | None:
    return doc.strip().splitlines()[0] if doc and doc.strip() else None


def _handler(endpoint: Any) -> tuple[str | None, str]:
    """``(controller, method)`` for a controller method, ``(None, function)`` for a plain function.

    A controller route is registered through ``functools.wraps``, so the endpoint still carries
    the ``__qualname__`` of the original method (``PostController.index``).
    """
    qualname = str(getattr(endpoint, "__qualname__", None) or getattr(endpoint, "__name__", "?"))
    owner, _, name = qualname.rpartition(".")
    owner = owner.rpartition(".<locals>.")[2]       # a class defined inside a function (tests)
    return (owner or None), name or qualname


def _default_text(value: Any) -> str | None:
    if value is None or value is PydanticUndefined or value is Ellipsis:
        return None
    return repr(value)[:60]


def _constraints(info: Any) -> list[str]:
    """``["ge 1", "le 100"]`` from the rules of a ``Query(...)``, ``Field(...)`` and the like."""
    rules: list[str] = []
    for meta in getattr(info, "metadata", None) or []:
        items = ({f.name: getattr(meta, f.name) for f in dataclasses.fields(meta)} if dataclasses.is_dataclass(meta)
                 else dict(getattr(meta, "__dict__", {})))
        rules += [f"{key} {value}" for key, value in items.items() if value is not None]
    return rules


def _schema_fields(model: Any) -> list[dict[str, Any]]:
    """The fields of a Pydantic model class (nothing for ``dict``, ``int`` and other plain types)."""
    fields = getattr(model, "model_fields", None) if isinstance(model, type) else None
    return [{
        "name": name,
        "type": _type_name(field.annotation),
        "required": field.is_required(),
        "default": None if field.is_required() else _default_text(field.default),
        "description": field.description,
        "rules": _constraints(field),
    } for name, field in (fields or {}).items()]


def _schema(tp: Any) -> dict[str, Any] | None:
    """``{name, many, fields}`` for a body or response type: ``list[PostResponse]`` is many ``PostResponse``."""
    if tp is _EMPTY or tp is None:
        return None
    many = False
    origin = typing.get_origin(tp)
    if origin in (list, set, frozenset, tuple, collections.abc.Sequence):
        args = typing.get_args(tp)
        tp, many = (args[0] if args else None), True
    elif origin in (typing.Union, types.UnionType):
        options = [a for a in typing.get_args(tp) if a is not type(None)]
        tp = options[0] if len(options) == 1 else tp
    if tp is None:
        return None
    return {"name": _type_name(tp), "many": many, "fields": _schema_fields(tp)}


# ── routes ────────────────────────────────────────────────────────────────────

@dataclass
class _Flat:
    route: Any
    path: str
    endpoint: Any
    tags: list[Any]
    status_code: int | None
    response_model: Any
    dependant: Any
    dependencies: list[Any]
    path_regex: Any
    responses: dict[Any, Any]
    deprecated: bool | None


def _flat_routes(app: FastAPI) -> Iterator[_Flat]:
    """Every route of *app* with its full path.

    Recent FastAPI keeps an included router as one lazy ``_IncludedRouter`` entry in ``app.routes``
    and exposes the flattened routes (with the prefix and tags of the include) through
    ``effective_route_contexts()``.  Older versions put the routes in ``app.routes`` directly.
    Both are read here by attribute, so no private FastAPI class is imported.
    """
    for route in app.routes:
        contexts: Any = getattr(route, "effective_route_contexts", None)
        if callable(contexts):
            for ctx in cast(Any, contexts)():
                original = ctx.original_route

                def pick(name: str, default: Any = None, ctx: Any = ctx, original: Any = original) -> Any:
                    value = getattr(ctx, name, None)
                    return value if value is not None else getattr(original, name, default)

                yield _Flat(
                    route=original,
                    path=pick("path", "") or original.path,
                    endpoint=pick("endpoint"),
                    tags=list(pick("tags", []) or []),
                    status_code=pick("status_code"),
                    response_model=pick("response_model"),
                    dependant=pick("dependant"),
                    dependencies=list(pick("dependencies", []) or []),
                    path_regex=pick("path_regex"),
                    responses=dict(pick("responses", {}) or {}),
                    deprecated=pick("deprecated"),
                )
        else:
            yield _Flat(
                route=route,
                path=getattr(route, "path", ""),
                endpoint=getattr(route, "endpoint", None),
                tags=list(getattr(route, "tags", None) or []),
                status_code=getattr(route, "status_code", None),
                response_model=getattr(route, "response_model", None),
                dependant=getattr(route, "dependant", None),
                dependencies=list(getattr(route, "dependencies", None) or []),
                path_regex=getattr(route, "path_regex", None),
                responses=dict(getattr(route, "responses", None) or {}),
                deprecated=getattr(route, "deprecated", None),
            )


def _walk_dependants(dependant: Any) -> Iterator[Any]:
    for sub in getattr(dependant, "dependencies", None) or []:
        yield sub
        yield from _walk_dependants(sub)


def _signature_types(endpoint: Any) -> dict[str, tuple[Any, Any]]:
    """``{parameter: (type, default)}`` of a handler, with string annotations resolved when possible."""
    try:
        hints = typing.get_type_hints(endpoint, include_extras=True)
    except Exception:
        hints = {}
    result: dict[str, tuple[Any, Any]] = {}
    for name, param in inspect.signature(endpoint).parameters.items():
        tp = hints.get(name, param.annotation)
        if typing.get_origin(tp) is typing.Annotated:
            tp = typing.get_args(tp)[0]
        result[name] = (tp, param.default)
    return result


def _param_row(kind: str, param: Any, types_: dict[str, tuple[Any, Any]]) -> dict[str, Any]:
    tp, signature_default = types_.get(param.name, (_EMPTY, _EMPTY))
    info = getattr(param, "field_info", None)
    if info is not None:
        required = kind == "path" or info.is_required()
        default = None if required else _default_text(info.default)
        if default is None and not required and getattr(info, "default_factory", None):
            default = "factory()"
    else:
        required = kind == "path" or signature_default is _EMPTY
        default = None if required else _default_text(getattr(signature_default, "default", signature_default))
    row: dict[str, Any] = {
        "name": param.name,
        "type": _type_name(tp),
        "required": required,
        "default": default,
        "description": getattr(info, "description", None),
        "rules": _constraints(info),
    }
    if kind == "body":
        row["schema"] = _schema(tp)
    return row


def _params(flat: _Flat) -> dict[str, list[dict[str, Any]]]:
    """The inputs of a route: path, query, header, cookie and body parameters with type, default and rules."""
    types_ = _signature_types(flat.endpoint)
    return {
        key: [_param_row(key, p, types_) for p in getattr(flat.dependant, attr, None) or []]
        for key, attr in (("path", "path_params"), ("query", "query_params"), ("headers", "header_params"),
                          ("cookies", "cookie_params"), ("body", "body_params"))
    }


def _closure(func: Any) -> dict[str, Any]:
    """The values a nested function captured, by name (empty if it captured nothing readable)."""
    try:
        return {name: cell.cell_contents for name, cell in zip(func.__code__.co_freevars, func.__closure__ or ())}
    except (AttributeError, ValueError):
        return {}


_REQUIRES = {"require_permission": ("permission", "permissions"), "require_role": ("role", "roles")}


def _dependency_label(call: Any) -> str:
    """A readable name for a dependency.

    ``require_permission("users:read")`` and ``require_role("admin")`` return a nested function called
    ``_check``, which says nothing.  They are shown by what they require: ``permission: users:read``.
    """
    qualname = str(getattr(call, "__qualname__", repr(call)))
    factory, _, inner = qualname.partition(".<locals>.")
    if getattr(call, "__module__", "") == "forgeapi.permissions.dependencies" and factory in _REQUIRES:
        kind, variable = _REQUIRES[factory]
        required = _closure(call).get(variable)
        if required:
            return f"{kind}: {', '.join(str(r) for r in required)}"
    return inner or qualname


def _access(flat: _Flat) -> tuple[bool, list[str]]:
    """``(needs login, other dependencies)``: a dependency from ``forgeapi.auth`` means the route needs a user."""
    calls = [d.call for d in _walk_dependants(flat.dependant) if getattr(d, "call", None)]
    calls += [d.dependency for d in flat.dependencies if getattr(d, "dependency", None)]
    needs_login = False
    others: list[str] = []
    for call in calls:
        if (getattr(call, "__module__", "") or "").startswith("forgeapi.auth"):
            needs_login = True
        else:
            others.append(_dependency_label(call))
    return needs_login, sorted(set(others))


def _usage(flat: _Flat, methods: list[str], entries: Iterable[RequestEntry]) -> dict[str, Any]:
    """Calls, errors and timing of a route, from the requests the dashboard has recorded."""
    calls = errors = 0
    total = longest = 0.0
    last_status: int | None = None
    recent: list[dict[str, Any]] = []
    if flat.path_regex is not None and "WS" not in methods:
        for entry in entries:                                   # newest first
            if entry.method not in methods or not flat.path_regex.match(entry.path):
                continue
            if calls == 0:
                last_status = entry.status
            calls += 1
            errors += 1 if (entry.status or 0) >= 400 else 0
            total += entry.duration_ms or 0.0
            longest = max(longest, entry.duration_ms or 0.0)
            if len(recent) < RECENT:
                recent.append({"id": entry.id, "method": entry.method, "path": entry.path, "status": entry.status,
                               "duration_ms": entry.duration_ms, "timestamp": entry.timestamp})
    return {
        "calls": calls,
        "errors": errors,
        "avg_ms": round(total / calls, 3) if calls else None,
        "max_ms": round(longest, 3) if calls else None,
        "last_status": last_status,
        "recent": recent,
    }


def describe_routes(app: FastAPI, entries: Iterable[RequestEntry] = ()) -> list[dict[str, Any]]:
    """Every API and WebSocket route of *app* except the dashboard's own, with inputs, output, access and usage."""
    recorded = list(entries)
    rows: list[dict[str, Any]] = []
    for flat in _flat_routes(app):
        if isinstance(flat.route, APIRoute):
            methods = sorted((flat.route.methods or set()) - {"HEAD"})
        elif isinstance(flat.route, APIWebSocketRoute):
            methods = ["WS"]
        else:
            continue
        if flat.path == PATH or flat.path.startswith(PATH + "/"):
            continue
        controller, name = _handler(flat.endpoint)
        row: dict[str, Any] = {
            "methods": methods,
            "path": flat.path,
            "controller": controller,
            "handler": name,
            "module": getattr(flat.endpoint, "__module__", None),
            "file": None,
            "line": None,
            "summary": None,
            "description": None,
            "tags": [str(t) for t in flat.tags],
            "status_code": flat.status_code,
            "deprecated": bool(flat.deprecated),
            "params": {},
            "response": _type_name(flat.response_model) or None,
            "response_schema": _schema(flat.response_model),
            "responses": sorted(({"status": str(code), "description": (data or {}).get("description")}
                                 for code, data in flat.responses.items()), key=lambda r: r["status"]),
            "auth": False,
            "dependencies": [],
            **_usage(flat, methods, recorded),
        }
        # The details are best effort and independent: a missing source file or a FastAPI internal that
        # changed must not hide the route, nor the other details.
        original = inspect.unwrap(flat.endpoint)
        with contextlib.suppress(Exception):
            row["file"] = _shown_path(inspect.getsourcefile(original))
            row["line"] = inspect.getsourcelines(original)[1]
        with contextlib.suppress(Exception):
            doc = inspect.getdoc(original)
            row["summary"], row["description"] = _first_line(doc), doc or None
        with contextlib.suppress(Exception):
            row["params"] = _params(flat)
        with contextlib.suppress(Exception):
            row["auth"], row["dependencies"] = _access(flat)
        rows.append(row)
    return rows


# ── models ────────────────────────────────────────────────────────────────────

_KINDS = {
    "ForeignKeyFieldInstance": "fk",
    "OneToOneFieldInstance": "o2o",
    "ManyToManyFieldInstance": "m2m",
    "BackwardFKRelation": "backward_fk",
    "BackwardOneToOneRelation": "backward_o2o",
}
#: The schema PostgreSQL uses for a table that names none.
POSTGRES_DEFAULT_SCHEMA = "public"


def _dialect(connection_name: str) -> str | None:
    try:
        from tortoise import connections

        return str(connections.get(connection_name).capabilities.dialect)
    except Exception:
        return None


def _default(field: Any) -> str | None:
    if getattr(field, "auto_now_add", False):
        return "now, on create"
    if getattr(field, "auto_now", False):
        return "now, on every save"
    default = getattr(field, "default", None)
    if default is None:
        return None
    if callable(default):
        return f"{getattr(default, '__name__', 'callable')}()"
    return repr(default)[:60]


def _ordering(meta: Any) -> list[str]:
    rows = []
    for item in meta.ordering or ():
        name, order = item if isinstance(item, tuple) else (item, None)
        rows.append(("-" if getattr(order, "value", order) == "DESC" else "") + str(name))
    return rows


def _describe_field(name: str, field: Any) -> dict[str, Any]:
    kind = _KINDS.get(type(field).__name__, "field")
    related = getattr(field, "related_model", None)
    on_delete = getattr(field, "on_delete", None)
    return {
        "name": name,
        "type": type(field).__name__,
        "kind": kind,
        "pk": bool(getattr(field, "pk", False)),
        "null": bool(getattr(field, "null", False)),
        "unique": bool(getattr(field, "unique", False)) and kind != "m2m",
        "index": bool(getattr(field, "index", False)),
        "generated": bool(getattr(field, "generated", False)),
        "default": _default(field),
        "max_length": getattr(field, "max_length", None),
        "description": getattr(field, "description", None),
        "column": getattr(field, "source_field", None) if kind in ("fk", "o2o") else None,
        "related": getattr(related, "__name__", None),
        "related_name": getattr(field, "related_name", None) or None,
        "on_delete": str(getattr(on_delete, "value", on_delete)) if kind in ("fk", "o2o") and on_delete else None,
        "through": getattr(field, "through", None) if kind == "m2m" else None,
    }


def describe_models() -> list[dict[str, Any]]:
    """Every Tortoise model with its fields, relations and policy, or an empty list before Tortoise is initialised."""
    try:
        from tortoise import Tortoise
    except ImportError:
        return []
    from forgeapi.policies import gate

    policies = getattr(gate, "_policies", {})
    rows: list[dict[str, Any]] = []
    for app_label, models in Tortoise.apps.items():
        for name, model in models.items():
            meta = model._meta
            fields = [_describe_field(n, f) for n, f in meta.fields_map.items()]
            columns = {f["column"] for f in fields if f["column"]}       # owner_id: shown on the "owner" row
            fields = [f for f in fields if f["kind"] != "field" or f["name"] not in columns]
            policy = policies.get(model)
            dialect = _dialect(meta.default_connection)
            rows.append({
                "app": app_label,
                "name": name,
                "table": meta.db_table,
                # PostgreSQL has schemas: the one the model names, or "public" when it names none
                "schema": meta.schema or (POSTGRES_DEFAULT_SCHEMA if dialect == "postgres" else None),
                "pk": meta.pk_attr,
                "module": model.__module__,
                "file": _shown_path(inspect.getsourcefile(model)),
                "description": _first_line(model.__doc__),
                "mixins": [b.__name__ for b in model.__mro__[1:]
                           if b is not object and not b.__module__.startswith("tortoise")],
                "abstract": bool(meta.abstract),
                "unique_together": [list(group) for group in meta.unique_together or ()],
                "ordering": _ordering(meta),
                "policy": getattr(policy, "__name__", None),
                "fields": fields,
            })
    return sorted(rows, key=lambda r: (r["schema"] or "", r["app"], r["name"]))


def describe_database() -> list[dict[str, Any]]:
    """The database connections Tortoise opened: name, dialect and where it points (no login, no password)."""
    try:
        from tortoise import Tortoise, connections

        used: dict[str, int] = {}
        for _label, models in Tortoise.apps.items():
            for _name, model in models.items():
                used[model._meta.default_connection] = used.get(model._meta.default_connection, 0) + 1
        rows: list[dict[str, Any]] = []
        for conn in connections.all():
            dialect = conn.capabilities.dialect
            if dialect == "sqlite":
                target = _shown_path(getattr(conn, "filename", None))
            else:
                target = f"{getattr(conn, 'host', '?')}:{getattr(conn, 'port', '?')}/{getattr(conn, 'database', '?')}"
            rows.append({
                "name": conn.connection_name,
                "dialect": dialect,
                "client": type(conn).__name__,
                "target": target,
                "models": used.get(conn.connection_name, 0),
            })
        return rows
    except Exception:       # Tortoise is not initialised yet, or not installed
        return []
