"""Dev dashboard (/dev): recording, hooks, access rules, introspection and when it is on."""
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from pydantic import BaseModel
from starlette.testclient import TestClient

from tortoise import Tortoise, fields
from tortoise.models import Model

from forgeapi import Controller, Core, route
from forgeapi.auth import CurrentUser
from forgeapi.database import ModelMixin
from forgeapi.cli.commands.runserver_cmd import plan_processes
from forgeapi.config import KitConfig
from forgeapi.devtools.hooks import install_log_hook, install_sql_hook
from forgeapi.devtools.bodies import parse_body
from forgeapi.devtools.middleware import MAX_BODY, DevtoolsMiddleware
from forgeapi.devtools.provider import DevtoolsProvider
from forgeapi.devtools.router import _hostname, build_router
from forgeapi.devtools.settings import DEV_ENV, devtools_enabled
from forgeapi.devtools.store import RequestEntry, store
from forgeapi.policies import Policy, gate
from forgeapi.websocket import WebSocketController
from tests.conftest import UserModel


@pytest.fixture(autouse=True)
def empty_store():
    store.clear()
    yield
    store.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def recorded_app() -> FastAPI:
    """An app wrapped in the recording middleware, with a few routes to call."""
    app = FastAPI()
    app.add_middleware(DevtoolsMiddleware)

    @app.get("/ping")
    async def ping():
        return {"ok": True}

    @app.get("/devices")
    async def status():
        return {"ok": True}

    @app.post("/echo")
    async def echo(data: dict):
        return data

    @app.post("/size")
    async def size(request: Request):
        return {"size": len(await request.body())}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("bug")

    @app.get("/warn")
    async def warn():
        logging.getLogger("app.test").warning("careful now")
        return {"ok": True}

    return app


def make_entry(path: str = "/x", entry_id: str = "id1") -> RequestEntry:
    return RequestEntry(
        id=entry_id, method="GET", path=path, query_string="", client="127.0.0.1",
        headers={}, payload=None, timestamp="2026-12-03T10:00:00+00:00", status=200, duration_ms=1.5,
    )


def local_client(app: FastAPI) -> TestClient:
    """A client that looks like a browser on this machine opening http://localhost."""
    return TestClient(app, client=("127.0.0.1", 50000), base_url="http://localhost")


# ---------------------------------------------------------------------------
# Recording requests
# ---------------------------------------------------------------------------

class TestMiddleware:
    def test_records_method_path_status_and_time(self):
        # arrange + act: one request through the middleware
        TestClient(recorded_app()).get("/ping")

        # assert: it is in the store with its status and a duration
        entry = store.all()[0]
        assert (entry.method, entry.path, entry.status) == ("GET", "/ping", 200)
        assert entry.duration_ms is not None and entry.duration_ms >= 0

    def test_newest_request_is_first(self):
        client = TestClient(recorded_app())
        client.get("/ping")
        client.get("/devices")
        assert [e.path for e in store.all()] == ["/devices", "/ping"]

    def test_a_request_that_crashes_is_recorded_as_500(self):
        TestClient(recorded_app(), raise_server_exceptions=False).get("/boom")
        assert store.all()[0].status == 500

    def test_dashboard_and_docs_are_not_recorded_but_similar_paths_are(self):
        app = recorded_app()

        @app.get("/dev/anything")
        async def inside_dashboard():
            return {}

        client = TestClient(app)
        client.get("/dev/anything")
        client.get("/docs")
        client.get("/devices")          # starts with "/dev" but is not under it
        assert [e.path for e in store.all()] == ["/devices"]

    def test_websocket_connections_are_not_recorded(self):
        class EchoController(WebSocketController):
            prefix = "/echo"

        app = recorded_app()
        app.include_router(EchoController().router)
        with TestClient(app).websocket_connect("/echo/ws"):
            pass
        assert store.all() == []


class TestRecordedAsSent:
    """The dashboard is for development and local only, so nothing is hidden or changed."""

    def test_headers_and_query_are_recorded_as_sent(self):
        TestClient(recorded_app()).get(
            "/ping?token=abc&page=2", headers={"Authorization": "Bearer s3cret", "Cookie": "session=xyz"},
        )
        entry = store.all()[0]
        assert entry.headers["authorization"] == "Bearer s3cret"
        assert entry.headers["cookie"] == "session=xyz"
        assert entry.query_string == "token=abc&page=2"

    def test_json_body_is_recorded_and_still_reaches_the_app(self):
        body = {"email": "a@b.c", "password": "hunter2", "profile": {"api_token": "t", "city": "Sofia"}}
        response = TestClient(recorded_app()).post("/echo", json=body)

        # the middleware read the body and replayed it unchanged
        assert response.json() == body
        assert store.all()[0].payload == body

    def test_form_body_is_parsed(self):
        assert parse_body(b"user=ann&password=x", "application/x-www-form-urlencoded") == {"user": "ann", "password": "x"}

    def test_empty_body_is_none(self):
        assert parse_body(b"", "application/json") is None


class TestBodyCapture:
    def test_a_large_body_is_not_captured_and_still_reaches_the_app(self):
        payload = b'{"data": "' + b"x" * (MAX_BODY + 10) + b'"}'
        response = TestClient(recorded_app()).post("/size", content=payload, headers={"Content-Type": "application/json"})

        assert response.json() == {"size": len(payload)}
        assert store.all()[0].payload == f"<{len(payload)} bytes, not captured>"

    def test_a_body_that_is_not_json_or_a_form_is_left_alone(self):
        response = TestClient(recorded_app()).post("/size", content=b"hello", headers={"Content-Type": "text/plain"})

        assert response.json() == {"size": 5}
        assert store.all()[0].payload == "<5 bytes, not captured>"


# ---------------------------------------------------------------------------
# Hooks: SQL and logs
# ---------------------------------------------------------------------------

class TestSqlHook:
    async def test_queries_of_a_request_are_recorded_with_time_and_place(self, db):
        app = FastAPI()
        app.add_middleware(DevtoolsMiddleware)

        @app.get("/users")
        async def users():
            return len(await UserModel.all())

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.get("/users")

        queries = store.all()[0].queries
        assert queries, "no SQL was recorded"
        assert "test_perm_users" in queries[0].sql
        assert queries[0].duration_ms >= 0
        assert "test_devtools.py" in queries[0].location      # the handler, not Tortoise

    async def test_queries_outside_a_request_are_ignored(self, db):
        install_sql_hook()
        await UserModel.all()          # nothing to record into, and nothing breaks
        assert store.all() == []

    async def test_installing_twice_does_not_wrap_twice(self, db):
        from tortoise.backends.sqlite.client import SqliteClient

        install_sql_hook()
        install_sql_hook()
        assert getattr(SqliteClient.execute_query, "_forgeapi_devtools", False)
        assert not getattr(SqliteClient.execute_query.__wrapped__, "_forgeapi_devtools", False)


class TestLogHook:
    def test_log_lines_of_a_request_are_recorded(self):
        install_log_hook()
        TestClient(recorded_app()).get("/warn")

        logs = store.all()[0].logs
        assert [(l.level, l.logger, l.message) for l in logs] == [("WARNING", "app.test", "careful now")]


# ---------------------------------------------------------------------------
# The dashboard's routes and who may open them
# ---------------------------------------------------------------------------

class TestRouter:
    @pytest.fixture
    def client(self):
        app = FastAPI()
        app.include_router(build_router())
        return local_client(app)

    def test_page_is_served_with_a_strict_policy(self, client):
        response = client.get("/dev")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "ForgeAPI" in response.text
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"

    def test_requests_are_listed_newest_first(self, client):
        store.add(make_entry("/first", "a"))
        store.add(make_entry("/second", "b"))

        rows = client.get("/dev/api/requests").json()

        assert [r["path"] for r in rows] == ["/second", "/first"]

    def test_request_detail_and_unknown_id(self, client):
        store.add(make_entry("/one", "abc"))

        assert client.get("/dev/api/requests/abc").json()["path"] == "/one"
        assert client.get("/dev/api/requests/nope").status_code == 404

    def test_clear_empties_the_store(self, client):
        store.add(make_entry())

        assert client.delete("/dev/api/requests").json() == {"cleared": True}
        assert client.get("/dev/api/requests").json() == []

    def test_a_remote_client_gets_404(self):
        app = FastAPI()
        app.include_router(build_router())
        remote = TestClient(app, client=("10.0.0.5", 50000), base_url="http://localhost")

        assert remote.get("/dev").status_code == 404
        assert remote.get("/dev/api/requests").status_code == 404

    def test_another_site_name_in_host_gets_404(self):
        # DNS rebinding: the browser connects to 127.0.0.1 but the page belongs to evil.example
        app = FastAPI()
        app.include_router(build_router())
        rebound = TestClient(app, client=("127.0.0.1", 50000), base_url="http://evil.example")

        assert rebound.get("/dev").status_code == 404

    def test_hostname_with_port_and_ipv6(self):
        assert _hostname("localhost:8000") == "localhost"
        assert _hostname("[::1]:8000") == "::1"
        assert _hostname("") == ""


class TestIntrospection:
    def test_routes_show_controller_handler_and_websocket(self):
        class PostController(Controller):
            prefix = "/posts"

            @route.get("/")
            async def index(self):
                return []

        class ChatController(WebSocketController):
            prefix = "/chat"

        app = FastAPI()
        app.include_router(PostController().router)
        app.include_router(ChatController().router)
        app.include_router(build_router())

        rows = local_client(app).get("/dev/api/routes").json()
        by_path = {r["path"]: r for r in rows}

        assert by_path["/posts/"]["controller"] == "PostController"
        assert by_path["/posts/"]["handler"] == "index"
        assert by_path["/posts/"]["methods"] == ["GET"]
        assert by_path["/chat/ws"]["methods"] == ["WS"]
        assert not any(p.startswith("/dev") for p in by_path)      # the dashboard hides itself

    async def test_models_list_fields_with_flags(self, db):
        app = FastAPI()
        app.include_router(build_router())
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            models = (await client.get("/dev/api/models")).json()

        user = next(m for m in models if m["name"] == "UserModel")
        assert user["table"] == "test_perm_users"
        field_id = next(f for f in user["fields"] if f["name"] == "id")
        assert field_id["type"] == "IntField" and field_id["pk"] is True


# ---------------------------------------------------------------------------
# When the dashboard exists at all
# ---------------------------------------------------------------------------

def fake_cfg(debug: bool):
    return SimpleNamespace(project=SimpleNamespace(debug=debug))


class TestWhenEnabled:
    @pytest.mark.parametrize("debug, env_value, expected", [
        (True, "1", True),
        (True, None, False),      # a server not started by `forgeapi runserver`
        (False, "1", False),      # "debug" is off in config/app.py
        (False, None, False),
    ])
    def test_needs_debug_in_config_and_a_dev_server(self, monkeypatch, debug, env_value, expected):
        if env_value is None:
            monkeypatch.delenv(DEV_ENV, raising=False)
        else:
            monkeypatch.setenv(DEV_ENV, env_value)
        assert devtools_enabled(fake_cfg(debug)) is expected

    def test_provider_does_nothing_when_disabled(self, monkeypatch):
        monkeypatch.delenv(DEV_ENV, raising=False)
        app = FastAPI()
        provider = DevtoolsProvider(app, fake_cfg(debug=True))
        provider.register()
        provider.boot()

        assert app.user_middleware == []
        assert local_client(app).get("/dev").status_code == 404

    def test_provider_serves_the_dashboard_and_records_when_enabled(self, monkeypatch):
        monkeypatch.setenv(DEV_ENV, "1")
        app = FastAPI()

        @app.get("/ping")
        async def ping():
            return {"ok": True}

        provider = DevtoolsProvider(app, fake_cfg(debug=True))
        provider.register()
        provider.boot()

        client = local_client(app)
        client.get("/ping")
        assert client.get("/dev").status_code == 200
        assert [r["path"] for r in client.get("/dev/api/requests").json()] == ["/ping"]

    def test_core_wires_it_only_in_dev(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        dev_cfg = KitConfig(project={"debug": True})

        monkeypatch.delenv(DEV_ENV, raising=False)
        names = [type(p).__name__ for p in Core(FastAPI(), config=dev_cfg).providers]
        assert "DevtoolsProvider" not in names

        monkeypatch.setenv(DEV_ENV, "1")
        names = [type(p).__name__ for p in Core(FastAPI(), config=dev_cfg).providers]
        assert "DevtoolsProvider" in names

        names = [type(p).__name__ for p in Core(FastAPI(), config=KitConfig()).providers]
        assert "DevtoolsProvider" not in names           # DEV_ENV set but "debug" is off

    def test_runserver_marks_the_server_process_as_dev(self):
        cfg = KitConfig()
        cfg._provided = set()
        server = plan_processes(cfg, app_path="main:app", host="127.0.0.1", port=8000, reload=True)[0]

        assert server.env[DEV_ENV] == "1"


# ---------------------------------------------------------------------------
# Routes and models in detail
# ---------------------------------------------------------------------------

class ArticleIn(BaseModel):
    title: str


class ArticleOut(BaseModel):
    id: int


class DtTag(Model):
    id = fields.IntField(primary_key=True)
    name = fields.CharField(max_length=50, unique=True, description="Display name")

    class Meta:
        table = "dt_tags"


class DtOwner(ModelMixin, Model):
    id = fields.IntField(primary_key=True)
    email = fields.CharField(max_length=255, unique=True)

    class Meta:
        table = "dt_owners"


class DtArticle(ModelMixin, Model):
    """A published article."""

    id = fields.IntField(primary_key=True)
    title = fields.CharField(max_length=200, db_index=True, default="untitled")
    created_at = fields.DatetimeField(auto_now_add=True)
    owner = fields.ForeignKeyField("models.DtOwner", related_name="articles", on_delete=fields.CASCADE)
    tags = fields.ManyToManyField("models.DtTag", related_name="articles")

    class Meta:
        table = "dt_articles"
        unique_together = (("title", "owner"),)
        ordering = ["-created_at"]


@pytest.fixture
async def blog_db():
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["tests.test_devtools"]})
    await Tortoise.generate_schemas()
    yield
    await Tortoise.close_connections()


def dashboard_client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    return httpx.AsyncClient(transport=transport, base_url="http://localhost")


class TestRouteDetails:
    @pytest.fixture
    def rows(self):
        class ArticleController(Controller):
            prefix = "/articles"
            tags = ["articles"]

            @route.get("/", response_model=list[ArticleOut])
            async def index(self, page: int = 1, q: str | None = None):
                """List articles."""

            @route.post("/{owner_id}", status_code=201)
            async def store(self, owner_id: int, data: ArticleIn, user: CurrentUser):
                pass

        app = FastAPI()
        app.include_router(ArticleController().router)
        app.include_router(build_router())
        return {(r["methods"][0], r["path"]): r for r in local_client(app).get("/dev/api/routes").json()}

    def test_inputs_come_from_the_handler_signature(self, rows):
        index = rows[("GET", "/articles/")]
        assert index["params"]["query"] == [
            {"name": "page", "type": "int", "required": False, "default": "1", "description": None, "rules": []},
            {"name": "q", "type": "str | None", "required": False, "default": None, "description": None, "rules": []},
        ]
        store = rows[("POST", "/articles/{owner_id}")]
        assert store["params"]["path"] == [
            {"name": "owner_id", "type": "int", "required": True, "default": None, "description": None, "rules": []},
        ]
        assert [p["type"] for p in store["params"]["body"]] == ["ArticleIn"]

    def test_output_summary_and_status(self, rows):
        index = rows[("GET", "/articles/")]
        assert index["response"] == "list[ArticleOut]"
        assert index["summary"] == "List articles."
        assert index["file"].endswith("test_devtools.py")
        assert rows[("POST", "/articles/{owner_id}")]["status_code"] == 201

    def test_a_route_with_an_auth_dependency_needs_login(self, rows):
        assert rows[("POST", "/articles/{owner_id}")]["auth"] is True
        assert rows[("GET", "/articles/")]["auth"] is False

    def test_calls_errors_and_timing_come_from_recorded_requests(self):
        class ArticleController(Controller):
            prefix = "/articles"

            @route.get("/{article_id}")
            async def show(self, article_id: int): ...

        app = FastAPI()
        app.include_router(ArticleController().router)
        app.include_router(build_router())

        def entry(path, status, ms, method="GET"):
            e = make_entry(path, f"{method}{path}{status}")
            e.method, e.status, e.duration_ms = method, status, ms
            return e

        store.add(entry("/articles/1", 200, 10.0))
        store.add(entry("/articles/2", 404, 30.0))
        store.add(entry("/other", 200, 99.0))                       # another URL: not counted
        store.add(entry("/articles/3", 200, 5.0, method="POST"))   # another method: not counted

        row = next(r for r in local_client(app).get("/dev/api/routes").json() if r["path"] == "/articles/{article_id}")
        assert (row["calls"], row["errors"], row["avg_ms"], row["max_ms"]) == (2, 1, 20.0, 30.0)
        assert row["last_status"] == 404         # the newest of the two (store.add puts the newest first)

    def test_permission_and_role_checks_say_what_they_require(self):
        from forgeapi.permissions import RequirePermission, RequireRole

        class AdminController(Controller):
            prefix = "/admin"

            @route.get("/users", dependencies=[RequirePermission("users:read", guard="admin")])
            async def users(self): ...

            @route.get("/stats", dependencies=[RequireRole("admin", "manager")])
            async def stats(self): ...

            @route.get("/workers/{worker_id}")
            async def worker(self, worker_id: int, actor=RequirePermission("workers:read", "workers:write")): ...

        app = FastAPI()
        app.include_router(AdminController().router)
        app.include_router(build_router())
        rows = {r["handler"]: r for r in local_client(app).get("/dev/api/routes").json()}

        assert rows["users"]["dependencies"] == ["permission: users:read"]
        assert rows["stats"]["dependencies"] == ["role: admin, manager"]
        assert rows["worker"]["dependencies"] == ["permission: workers:read, workers:write"]    # also as a parameter

    def test_other_dependencies_keep_their_own_name(self):
        from fastapi import Depends

        def get_session():
            return None

        class ThingController(Controller):
            prefix = "/things"

            @route.get("/", dependencies=[Depends(get_session)])
            async def index(self): ...

        app = FastAPI()
        app.include_router(ThingController().router)
        app.include_router(build_router())
        row = next(r for r in local_client(app).get("/dev/api/routes").json() if r["handler"] == "index")

        assert row["dependencies"] == ["get_session"]

    def test_a_route_without_requests_has_empty_usage(self, rows):
        row = rows[("GET", "/articles/")]
        assert (row["calls"], row["errors"], row["avg_ms"], row["last_status"]) == (0, 0, None, None)


class TestModelDetails:
    async def test_relations_constraints_and_meta(self, blog_db):
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            models = {m["name"]: m for m in (await client.get("/dev/api/models")).json()}

        article = models["DtArticle"]
        by_name = {f["name"]: f for f in article["fields"]}
        owner = by_name["owner"]
        assert (owner["kind"], owner["related"], owner["column"], owner["on_delete"]) == ("fk", "DtOwner", "owner_id", "CASCADE")
        assert "owner_id" not in by_name                     # shown on the "owner" row, not twice
        assert by_name["tags"]["kind"] == "m2m" and by_name["tags"]["related"] == "DtTag" and by_name["tags"]["through"]
        assert by_name["title"]["max_length"] == 200 and by_name["title"]["index"] and by_name["title"]["default"] == "'untitled'"
        assert by_name["created_at"]["default"] == "now, on create"
        assert by_name["id"]["pk"] is True and by_name["id"]["generated"] is True
        assert article["unique_together"] == [["title", "owner"]]
        assert article["ordering"] == ["-created_at"]
        assert article["description"] == "A published article."
        assert article["mixins"] == ["ModelMixin"] and article["table"] == "dt_articles" and article["pk"] == "id"

        backward = next(f for f in models["DtOwner"]["fields"] if f["name"] == "articles")
        assert (backward["kind"], backward["related"]) == ("backward_fk", "DtArticle")
        assert next(f for f in models["DtTag"]["fields"] if f["name"] == "name")["description"] == "Display name"

    async def test_policy_registered_for_a_model_is_shown(self, blog_db, monkeypatch):
        class DtOwnerPolicy(Policy):
            pass

        monkeypatch.setitem(gate._policies, DtOwner, DtOwnerPolicy)
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            models = {m["name"]: m for m in (await client.get("/dev/api/models")).json()}

        assert models["DtOwner"]["policy"] == "DtOwnerPolicy"
        assert models["DtArticle"]["policy"] is None

    async def test_row_count_is_read_on_request(self, blog_db):
        await DtOwner.create(email="a@example.com")
        await DtOwner.create(email="b@example.com")
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            assert (await client.get("/dev/api/models/models/DtOwner/count")).json() == {"count": 2, "error": None}
            assert (await client.get("/dev/api/models/models/Nope/count")).status_code == 404

    async def test_row_count_is_local_only(self, blog_db):
        app = FastAPI()
        app.include_router(build_router())
        transport = httpx.ASGITransport(app=app, client=("10.0.0.5", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as remote:
            assert (await remote.get("/dev/api/models/models/DtOwner/count")).status_code == 404


class TestDatabase:
    async def test_dialect_connection_and_target_are_listed(self, blog_db):
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            rows = (await client.get("/dev/api/database")).json()

        # every loaded model (the Dt* ones and the UserModel imported above) uses the "default" connection,
        # an in-memory SQLite database
        loaded = sum(len(models) for _label, models in Tortoise.apps.items())
        assert rows == [{"name": "default", "dialect": "sqlite", "client": "SqliteClient", "target": ":memory:", "models": loaded}]

    def test_without_a_connection_the_list_is_empty(self):
        from forgeapi.devtools.introspect import describe_database

        assert describe_database() == []

    async def test_database_is_local_only(self, blog_db):
        app = FastAPI()
        app.include_router(build_router())
        transport = httpx.ASGITransport(app=app, client=("10.0.0.5", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as remote:
            assert (await remote.get("/dev/api/database")).status_code == 404


class TestRouteFullDetails:
    @pytest.fixture
    def app(self):
        import inspect
        from typing import Annotated

        from fastapi import Query
        from pydantic import Field

        class SignupIn(BaseModel):
            email: str
            password: str = Field(min_length=8, description="At least eight characters")

        class UserController(Controller):
            prefix = "/users"

            @route.get("/", response_model=list[ArticleOut], responses={404: {"description": "Not found"}})
            async def index(self, q: str | None = None, limit: int = Query(20, ge=1, le=100, description="Page size"),
                            page: Annotated[int, Query(ge=1)] = 1):
                """List users.

                Longer text about filters and paging.
                """

            @route.post("/", status_code=201, response_model=ArticleOut, deprecated=True)
            async def store(self, data: SignupIn): ...

        application = FastAPI()
        application.include_router(UserController().router)
        application.include_router(build_router())
        application.state.index_line = inspect.getsourcelines(UserController.index)[1]
        return application

    @pytest.fixture
    def rows(self, app):
        return {r["handler"]: r for r in local_client(app).get("/dev/api/routes").json()}

    def test_query_defaults_and_rules_are_values_not_objects(self, rows):
        query = {p["name"]: p for p in rows["index"]["params"]["query"]}

        # `limit: int = Query(20, ...)` shows 20, not "Query(20)"
        assert query["limit"] == {"name": "limit", "type": "int", "required": False, "default": "20",
                                  "description": "Page size", "rules": ["ge 1", "le 100"]}
        assert query["page"]["default"] == "1" and query["page"]["rules"] == ["ge 1"]     # Annotated[int, Query(ge=1)]
        assert query["q"]["default"] is None and query["q"]["required"] is False

    def test_full_description_and_place_in_the_source(self, rows, app):
        index = rows["index"]
        assert index["summary"] == "List users."
        assert index["description"] == "List users.\n\nLonger text about filters and paging."
        assert index["line"] == app.state.index_line and index["file"].endswith("test_devtools.py")

    def test_response_schema_and_other_declared_responses(self, rows):
        index = rows["index"]
        assert index["response_schema"]["name"] == "ArticleOut" and index["response_schema"]["many"] is True
        assert [f["name"] for f in index["response_schema"]["fields"]] == ["id"]
        assert index["responses"] == [{"status": "404", "description": "Not found"}]

    def test_body_schema_lists_the_fields_with_rules(self, rows):
        store_ = rows["store"]
        schema = store_["params"]["body"][0]["schema"]

        assert store_["deprecated"] is True and store_["status_code"] == 201
        assert schema["name"] == "SignupIn" and schema["many"] is False
        password = next(f for f in schema["fields"] if f["name"] == "password")
        assert (password["required"], password["rules"], password["description"]) == (True, ["min_length 8"], "At least eight characters")

    def test_the_five_newest_requests_are_listed(self, app):
        for i in range(7):
            entry = make_entry("/users/", f"id{i}")
            entry.duration_ms = float(i)
            store.add(entry)          # the newest ends up first

        index = next(r for r in local_client(app).get("/dev/api/routes").json() if r["handler"] == "index")

        assert index["calls"] == 7
        assert [r["id"] for r in index["recent"]] == ["id6", "id5", "id4", "id3", "id2"]

    def test_a_missing_source_does_not_hide_the_other_details(self):
        namespace: dict = {}
        exec("async def dynamic(q: int = 1): ...", namespace)           # a function with no source file
        application = FastAPI()
        application.add_api_route("/dynamic", namespace["dynamic"])
        application.include_router(build_router())

        row = next(r for r in local_client(application).get("/dev/api/routes").json() if r["path"] == "/dynamic")

        assert row["line"] is None and row["file"] is None
        assert [p["name"] for p in row["params"]["query"]] == ["q"]      # still there


class TestModelSchemas:
    async def test_schema_comes_from_meta_and_is_none_without_one_on_sqlite(self, blog_db, monkeypatch):
        monkeypatch.setattr(DtTag._meta, "schema", "billing")          # `class Meta: schema = "billing"`
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            models = {m["name"]: m for m in (await client.get("/dev/api/models")).json()}

        assert models["DtTag"]["schema"] == "billing"
        assert models["DtOwner"]["schema"] is None          # SQLite has no schemas

    async def test_postgres_tables_without_a_schema_are_in_public(self, blog_db, monkeypatch):
        from forgeapi.devtools import introspect

        monkeypatch.setattr(introspect, "_dialect", lambda connection_name: "postgres")
        monkeypatch.setattr(DtTag._meta, "schema", "billing")
        app = FastAPI()
        app.include_router(build_router())
        async with dashboard_client(app) as client:
            models = (await client.get("/dev/api/models")).json()

        assert {m["name"]: m["schema"] for m in models if m["name"].startswith("Dt")} == {
            "DtArticle": "public", "DtOwner": "public", "DtTag": "billing",
        }
        assert [m["schema"] for m in models] == sorted(m["schema"] for m in models)      # ordered by schema
