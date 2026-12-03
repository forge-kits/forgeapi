"""Provider.startup() / shutdown(): Core runs them around the lifespan the app already has."""
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

from forgeapi import Core, Provider
from forgeapi.config import KitConfig


@pytest.fixture(autouse=True)
def in_tmp_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def make_provider(name, events, *, fail_in=None):
    """A provider that notes in *events* when it starts and stops, and can fail in one of them."""
    class Recording(Provider):
        async def startup(self) -> None:
            events.append(f"{name}:startup")
            if fail_in == "startup":
                raise RuntimeError(f"{name} cannot start")

        async def shutdown(self) -> None:
            events.append(f"{name}:shutdown")
            if fail_in == "shutdown":
                raise RuntimeError(f"{name} cannot stop")

    Recording.__name__ = f"{name}Provider"
    return Recording


def make_app(events, *, own_lifespan: bool) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        events.append("app:startup")
        yield {"flag": "from the app's lifespan"}          # lifespan state, read in a request below
        events.append("app:shutdown")

    app = FastAPI(lifespan=lifespan) if own_lifespan else FastAPI()

    @app.get("/flag")
    async def flag(request: Request):
        return {"flag": getattr(request.state, "flag", None)}

    return app


def core_with(app, *providers) -> Core:
    return Core(app, config=KitConfig(project={"providers": list(providers)}))


class TestOrder:
    def test_providers_start_before_the_apps_lifespan_and_stop_after_it(self):
        # arrange: an app WITH its own lifespan, and two providers
        events = []
        app = make_app(events, own_lifespan=True)
        core_with(app, make_provider("A", events), make_provider("B", events))

        # act: start and stop the server
        with TestClient(app):
            events.append("serving")

        # assert: in order on the way up, in reverse on the way down
        assert events == ["A:startup", "B:startup", "app:startup", "serving",
                          "app:shutdown", "B:shutdown", "A:shutdown"]

    def test_the_same_when_the_app_has_no_lifespan(self):
        events = []
        app = make_app(events, own_lifespan=False)
        core_with(app, make_provider("A", events), make_provider("B", events))

        with TestClient(app):
            events.append("serving")

        assert events == ["A:startup", "B:startup", "serving", "B:shutdown", "A:shutdown"]

    def test_the_state_the_apps_lifespan_yields_still_reaches_the_requests(self):
        events = []
        app = make_app(events, own_lifespan=True)
        core_with(app, make_provider("A", events))

        with TestClient(app) as client:
            assert client.get("/flag").json() == {"flag": "from the app's lifespan"}


class TestOldHooks:
    def test_a_handler_in_router_on_startup_still_runs_when_the_app_has_no_lifespan(self):
        events = []
        app = make_app(events, own_lifespan=False)
        app.router.on_startup.append(lambda: events.append("old:startup"))      # what third-party providers do
        app.router.on_shutdown.append(lambda: events.append("old:shutdown"))
        core_with(app, make_provider("A", events))

        with TestClient(app):
            pass

        assert events == ["A:startup", "old:startup", "old:shutdown", "A:shutdown"]


class TestFailures:
    def test_an_error_in_one_shutdown_does_not_stop_the_others(self):
        events = []
        app = make_app(events, own_lifespan=True)
        core_with(app, make_provider("A", events), make_provider("B", events, fail_in="shutdown"), make_provider("C", events))

        with TestClient(app):
            pass                                   # stopping must not raise

        assert events[-3:] == ["C:shutdown", "B:shutdown", "A:shutdown"]       # all three were asked, B failed in the middle

    def test_a_provider_that_fails_to_start_stops_the_ones_that_started(self):
        events = []
        app = make_app(events, own_lifespan=True)
        core_with(app, make_provider("A", events), make_provider("B", events, fail_in="startup"), make_provider("C", events))

        with pytest.raises(RuntimeError, match="B cannot start"):
            with TestClient(app):
                pass

        # A started and is stopped again; B never started; C and the app's lifespan were never reached
        assert events == ["A:startup", "B:startup", "A:shutdown"]


class TestBuiltInProviders:
    def test_broadcast_connects_even_when_the_app_has_its_own_lifespan(self, monkeypatch):
        # the reported bug: with FastAPI(lifespan=...) the old startup hooks were never called
        from forgeapi.broadcasting.manager import BroadcastManager

        events = []

        async def connect(self) -> None:
            events.append("broadcast:connect")

        async def disconnect(self) -> None:
            events.append("broadcast:disconnect")

        monkeypatch.setattr(BroadcastManager, "connect", connect)
        monkeypatch.setattr(BroadcastManager, "disconnect", disconnect)
        app = make_app(events, own_lifespan=True)
        cfg = KitConfig()
        cfg._provided = {"broadcast"}
        Core(app, config=cfg)

        with TestClient(app):
            pass

        assert events == ["broadcast:connect", "app:startup", "app:shutdown", "broadcast:disconnect"]
