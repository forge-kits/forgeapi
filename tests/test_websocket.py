"""WebSocketController: guards, event dispatch, dependencies of handlers, errors, hooks, registry, broadcast, origin."""
from types import SimpleNamespace
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, WebSocket
from pydantic import BaseModel
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from forgeapi.auth import CurrentUser, OptionalUser
from forgeapi.auth.facade import auth as auth_facade
from forgeapi.auth.guard import Guard
from forgeapi.auth.strategies.base import AuthStrategy
from forgeapi.exceptions import ForgeAPIConfigError
from forgeapi.permissions import RequirePermission, RequireRole
from forgeapi.policies import Policy, gate
from forgeapi.websocket import WebSocketController, event


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class MessageIn(BaseModel):
    text: str


def make_client(controller_cls) -> TestClient:
    app = FastAPI()
    app.include_router(controller_cls().router)
    return TestClient(app)


def connect(controller_cls, **kwargs):
    """Open a WebSocket to the controller's endpoint (``<prefix><path>``)."""
    return make_client(controller_cls).websocket_connect(f"{controller_cls.prefix}{controller_cls.path}", **kwargs)


class StubStrategy(AuthStrategy):
    """Answers with whatever user id the test sets, and counts how often it was asked."""

    def __init__(self, user_id):
        self.user_id = user_id
        self.calls = 0

    async def authenticate(self, request):
        self.calls += 1
        return self.user_id


def make_user_model(permissions=(), roles=()):
    class FakeUser:
        @staticmethod
        async def get_or_none(pk):
            async def can(*wanted, guard=None):
                return all(p in permissions for p in wanted)

            async def has_role(*wanted, guard=None):
                return any(r in roles for r in wanted)

            return SimpleNamespace(id=pk, name="Ann", is_active=True, can=can, has_role=has_role)

    return FakeUser


@pytest.fixture
def sign_in(monkeypatch):
    """Make a stub the guard of the app: ``sign_in(7, permissions={"chat:use"})``.  ``None`` is an anonymous client."""
    def install(user_id, *, permissions=(), roles=()) -> StubStrategy:
        strategy = StubStrategy(user_id)
        guard = Guard("web", strategy, user_model=make_user_model(permissions, roles))
        monkeypatch.setattr(auth_facade, "_guards", {"web": guard})
        monkeypatch.setattr(auth_facade, "_default", "web")
        return strategy

    return install


# ---------------------------------------------------------------------------
# Event dispatch
# ---------------------------------------------------------------------------

class TestEventDispatch:
    def test_event_data_is_validated_and_passed_to_the_handler(self):
        # arrange: a handler that takes a validated MessageIn
        class EchoController(WebSocketController):
            prefix = "/echo"

            @event("echo")
            async def echo(self, data: MessageIn) -> None:
                await self.send("echoed", {"text": data.text.upper()})

        # act: send the event
        with connect(EchoController) as ws:
            ws.send_json({"type": "echo", "data": {"text": "hi"}})
            # assert: the handler got a MessageIn and answered
            assert ws.receive_json() == {"type": "echoed", "data": {"text": "HI"}}

    def test_event_without_a_data_parameter(self):
        class PingController(WebSocketController):
            prefix = "/ping"

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

        with connect(PingController) as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong", "data": None}

    def test_events_are_inherited(self):
        class BaseSocket(WebSocketController):
            prefix = "/base"

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

        class ChildSocket(BaseSocket):
            prefix = "/child"

        with connect(ChildSocket) as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    def test_path_is_relative_to_prefix(self):
        class CustomPathController(WebSocketController):
            prefix = "/custom"
            path = "/socket"

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

        with connect(CustomPathController) as ws:      # /custom/socket
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"


# ---------------------------------------------------------------------------
# Bad messages: an error goes to the client, the connection stays open
# ---------------------------------------------------------------------------

class TestBadMessages:
    @pytest.fixture
    def controller(self):
        class StrictController(WebSocketController):
            prefix = "/strict"

            @event("echo")
            async def echo(self, data: MessageIn) -> None:
                await self.send("echoed", {"text": data.text})

        return StrictController

    def assert_still_works(self, ws):
        ws.send_json({"type": "echo", "data": {"text": "alive"}})
        assert ws.receive_json() == {"type": "echoed", "data": {"text": "alive"}}

    def test_invalid_json(self, controller):
        with connect(controller) as ws:
            ws.send_text("{not json")
            assert ws.receive_json()["data"]["code"] == "invalid_json"
            self.assert_still_works(ws)

    def test_message_without_type(self, controller):
        with connect(controller) as ws:
            ws.send_json({"data": {}})
            assert ws.receive_json()["data"]["code"] == "invalid_message"
            self.assert_still_works(ws)

    def test_binary_frame(self, controller):
        with connect(controller) as ws:
            ws.send_bytes(b"\x00")
            assert ws.receive_json()["data"]["code"] == "invalid_message"
            self.assert_still_works(ws)

    def test_unknown_event(self, controller):
        with connect(controller) as ws:
            ws.send_json({"type": "nope"})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["data"]["code"] == "unknown_event"
            self.assert_still_works(ws)

    def test_invalid_data(self, controller):
        with connect(controller) as ws:
            ws.send_json({"type": "echo", "data": {"text": 123}})
            error = ws.receive_json()
            assert error["data"]["code"] == "validation_error"
            assert error["data"]["detail"][0]["loc"] == ["text"]
            self.assert_still_works(ws)


# ---------------------------------------------------------------------------
# Lifecycle and registry
# ---------------------------------------------------------------------------

class TestLifecycle:
    def test_hooks_run_in_order_with_the_close_code(self):
        calls = []

        class HookController(WebSocketController):
            prefix = "/hooks"

            async def on_connect(self) -> None:
                calls.append("connect")

            async def on_disconnect(self, code: int) -> None:
                calls.append(f"disconnect:{code}")

        with connect(HookController):
            pass
        assert calls == ["connect", "disconnect:1000"]

    def test_connection_is_registered_while_open_and_removed_after(self):
        class CountController(WebSocketController):
            prefix = "/count"

            @event("count")
            async def count(self) -> None:
                await self.send("count", len(self.connections))

        with connect(CountController) as ws:
            ws.send_json({"type": "count"})
            assert ws.receive_json()["data"] == 1
        assert len(CountController.connections) == 0

    def test_each_controller_class_has_its_own_registry(self):
        class OneController(WebSocketController):
            prefix = "/one"

        class TwoController(WebSocketController):
            prefix = "/two"

        assert OneController.connections is not TwoController.connections

    def test_handler_crash_closes_with_1011_and_cleans_up(self):
        class CrashController(WebSocketController):
            prefix = "/crash"

            @event("boom")
            async def boom(self) -> None:
                raise RuntimeError("bug in the handler")

        with connect(CrashController) as ws:
            ws.send_json({"type": "boom"})
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1011
        assert len(CrashController.connections) == 0

    def test_on_connect_can_close_the_socket(self):
        class RefuseController(WebSocketController):
            prefix = "/refuse"

            async def on_connect(self) -> None:
                await self.close(4000, "go away")

        with connect(RefuseController) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4000


# ---------------------------------------------------------------------------
# Broadcast
# ---------------------------------------------------------------------------

class TestBroadcast:
    def test_send_reaches_only_the_sender_and_broadcast_reaches_everyone(self):
        class RoomController(WebSocketController):
            prefix = "/room"

            async def on_connect(self) -> None:
                await self.send("welcome")      # sent after the connection is registered

            @event("whisper")
            async def whisper(self, data: MessageIn) -> None:
                await self.send("whispered", {"text": data.text})

            @event("say")
            async def say(self, data: MessageIn) -> None:
                await self.broadcast("said", {"text": data.text})

        client = make_client(RoomController)
        with client.websocket_connect("/room/ws") as a, client.websocket_connect("/room/ws") as b:
            assert a.receive_json()["type"] == "welcome"
            assert b.receive_json()["type"] == "welcome"

            a.send_json({"type": "whisper", "data": {"text": "psst"}})       # send: only a
            assert a.receive_json() == {"type": "whispered", "data": {"text": "psst"}}

            a.send_json({"type": "say", "data": {"text": "hello"}})          # broadcast: a and b
            assert a.receive_json() == {"type": "said", "data": {"text": "hello"}}
            assert b.receive_json() == {"type": "said", "data": {"text": "hello"}}   # b got no "whispered" before it

    def test_broadcast_can_skip_the_sender(self):
        class RoomController(WebSocketController):
            prefix = "/room"

            async def on_connect(self) -> None:
                await self.send("welcome")

            @event("say")
            async def say(self, data: MessageIn) -> None:
                await self.broadcast("said", {"text": data.text}, include_self=False)

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

        client = make_client(RoomController)
        with client.websocket_connect("/room/ws") as a, client.websocket_connect("/room/ws") as b:
            a.receive_json()
            b.receive_json()
            a.send_json({"type": "say", "data": {"text": "hello"}})
            a.send_json({"type": "ping"})
            assert b.receive_json()["type"] == "said"
            assert a.receive_json()["type"] == "pong"     # the sender got no "said" before it


# ---------------------------------------------------------------------------
# guards: they run before the handshake
# ---------------------------------------------------------------------------

class TestGuards:
    def test_without_guards_the_socket_is_open_to_everyone(self):
        class PublicController(WebSocketController):
            prefix = "/public"

            async def on_connect(self) -> None:
                await self.send("hello")

        with connect(PublicController) as ws:
            assert ws.receive_json()["type"] == "hello"

    def test_current_user_guard_lets_a_signed_in_client_in(self, sign_in):
        sign_in(7)

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [CurrentUser]

            async def on_connect(self) -> None:
                await self.send("welcome")

        with connect(ChatController) as ws:
            assert ws.receive_json()["type"] == "welcome"

    def test_current_user_guard_stops_an_anonymous_client_before_the_handler_runs(self, sign_in):
        sign_in(None)
        ran = []

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [CurrentUser]

            async def on_connect(self) -> None:
                ran.append(True)

        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(ChatController):
                pass
        assert exc.value.status_code == 401
        assert ran == []

    def test_permission_guard(self, sign_in):
        sign_in(7, permissions={"chat:use"})

        class AllowedController(WebSocketController):
            prefix = "/allowed"
            guards = [RequirePermission("chat:use")]

            async def on_connect(self) -> None:
                await self.send("welcome")

        class DeniedController(WebSocketController):
            prefix = "/denied"
            guards = [RequirePermission("admin:all")]

        with connect(AllowedController) as ws:
            assert ws.receive_json()["type"] == "welcome"
        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(DeniedController):
                pass
        assert exc.value.status_code == 403

    def test_role_guard(self, sign_in):
        sign_in(7, roles={"manager"})

        class ManagersController(WebSocketController):
            prefix = "/managers"
            guards = [RequireRole("manager", "admin")]

            async def on_connect(self) -> None:
                await self.send("welcome")

        class AdminsController(WebSocketController):
            prefix = "/admins"
            guards = [RequireRole("admin")]

        with connect(ManagersController) as ws:
            assert ws.receive_json()["type"] == "welcome"
        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(AdminsController):
                pass
        assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Dependencies as parameters of handlers, like in a route
# ---------------------------------------------------------------------------

class TestHandlerDependencies:
    def test_on_connect_and_events_get_the_user_as_a_parameter(self, sign_in):
        sign_in(7)

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [CurrentUser]

            async def on_connect(self, user: CurrentUser) -> None:
                await self.send("welcome", {"id": user.id, "name": user.name})

            @event("whoami")
            async def whoami(self, user: CurrentUser) -> None:
                await self.send("you", {"id": user.id})

        with connect(ChatController) as ws:
            assert ws.receive_json() == {"type": "welcome", "data": {"id": 7, "name": "Ann"}}
            ws.send_json({"type": "whoami"})
            assert ws.receive_json() == {"type": "you", "data": {"id": 7}}

    def test_the_data_and_the_user_come_together(self, sign_in):
        sign_in(7)

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [CurrentUser]

            @event("message")
            async def message(self, data: MessageIn, user: CurrentUser) -> None:
                await self.send("said", {"user": user.id, "text": data.text})

        with connect(ChatController) as ws:
            ws.send_json({"type": "message", "data": {"text": "hi"}})
            assert ws.receive_json() == {"type": "said", "data": {"user": 7, "text": "hi"}}

    def test_dependencies_are_resolved_for_each_message(self, sign_in):
        strategy = sign_in(7)

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("whoami")
            async def whoami(self, user: CurrentUser) -> None:
                await self.send("you", {"id": user.id})

        with connect(ChatController) as ws:
            for _ in range(3):
                ws.send_json({"type": "whoami"})
                ws.receive_json()
        assert strategy.calls == 3

    def test_a_session_revoked_during_the_connection_is_noticed_on_the_next_message(self, sign_in):
        strategy = sign_in(7)

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("whoami")
            async def whoami(self, user: CurrentUser) -> None:
                await self.send("you", {"id": user.id})

        with connect(ChatController) as ws:
            ws.send_json({"type": "whoami"})
            assert ws.receive_json()["type"] == "you"

            strategy.user_id = None                        # signed out elsewhere
            ws.send_json({"type": "whoami"})
            error = ws.receive_json()
            assert (error["type"], error["data"]["code"]) == ("error", "http_401")

            strategy.user_id = 7                           # the connection itself survived
            ws.send_json({"type": "whoami"})
            assert ws.receive_json()["type"] == "you"

    def test_an_anonymous_client_in_on_connect_is_closed_with_4401(self, sign_in):
        sign_in(None)

        class ChatController(WebSocketController):
            prefix = "/chat"

            async def on_connect(self, user: CurrentUser) -> None:
                await self.send("welcome")

        with connect(ChatController) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4401

    def test_optional_user_is_none_for_an_anonymous_client(self, sign_in):
        sign_in(None)

        class FeedController(WebSocketController):
            prefix = "/feed"

            @event("who")
            async def who(self, user: OptionalUser) -> None:
                await self.send("you", {"anonymous": user is None})

        with connect(FeedController) as ws:
            ws.send_json({"type": "who"})
            assert ws.receive_json()["data"] == {"anonymous": True}

    def test_a_permission_of_one_event_is_checked_for_that_event_only(self, sign_in):
        sign_in(7, permissions={"chat:use"})

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [RequirePermission("chat:use")]

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

            @event("kick")
            async def kick(self, actor=RequirePermission("chat:moderate")) -> None:
                await self.send("kicked")

        with connect(ChatController) as ws:
            ws.send_json({"type": "kick"})
            error = ws.receive_json()
            assert (error["type"], error["data"]["code"]) == ("error", "http_403")
            ws.send_json({"type": "ping"})                     # the connection is fine, only that event is refused
            assert ws.receive_json()["type"] == "pong"

    def test_a_permission_of_one_event_lets_a_user_who_has_it_through(self, sign_in):
        sign_in(7, permissions={"chat:moderate"})

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("kick")
            async def kick(self, data: MessageIn, actor=RequirePermission("chat:moderate")) -> None:
                await self.send("kicked", {"by": actor.id, "who": data.text})

        with connect(ChatController) as ws:
            ws.send_json({"type": "kick", "data": {"text": "bob"}})
            assert ws.receive_json() == {"type": "kicked", "data": {"by": 7, "who": "bob"}}

    def test_dependencies_are_checked_before_the_data(self, sign_in):
        sign_in(None)

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("message")
            async def message(self, data: MessageIn, user: CurrentUser) -> None:
                await self.send("said")

        with connect(ChatController) as ws:
            ws.send_json({"type": "message", "data": {"text": 123}})     # invalid data AND not signed in
            assert ws.receive_json()["data"]["code"] == "http_401"        # an anonymous client learns nothing about the data

    def test_your_own_dependency_may_use_the_connection_and_other_dependencies(self, sign_in):
        sign_in(7)

        def tenant(user: CurrentUser) -> str:                  # a plain function, a sync one
            return f"tenant-{user.id}"

        async def host(ws: WebSocket) -> str:                  # takes the connection itself
            return ws.headers["host"]

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("where")
            async def where(self, t: Annotated[str, Depends(tenant)], h: Annotated[str, Depends(host)]) -> None:
                await self.send("where", {"tenant": t, "host": h})

        with connect(ChatController) as ws:
            ws.send_json({"type": "where"})
            assert ws.receive_json()["data"] == {"tenant": "tenant-7", "host": "testserver"}

    def test_a_dependency_used_twice_in_one_message_runs_once(self, sign_in):
        strategy = sign_in(7)

        def tenant(user: CurrentUser) -> str:
            return f"tenant-{user.id}"

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("both")
            async def both(self, user: CurrentUser, t: Annotated[str, Depends(tenant)]) -> None:
                await self.send("both", {"user": user.id, "tenant": t})

        with connect(ChatController) as ws:
            ws.send_json({"type": "both"})
            assert ws.receive_json()["data"] == {"user": 7, "tenant": "tenant-7"}
        assert strategy.calls == 1             # CurrentUser was asked for twice and evaluated once

    def test_a_dependency_with_a_parameter_a_socket_cannot_fill_closes_the_connection(self, sign_in):
        sign_in(7)

        def needs_query(page: int) -> int:                     # a query parameter: there is none on a socket
            return page

        class ChatController(WebSocketController):
            prefix = "/chat"

            @event("page")
            async def page(self, p: Annotated[int, Depends(needs_query)]) -> None:
                await self.send("page", {"p": p})

        with connect(ChatController) as ws:
            ws.send_json({"type": "page"})
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 1011                      # a mistake in the code, not the client's

    def test_mistakes_in_the_handlers_are_reported_when_the_class_is_defined(self):
        with pytest.raises(ForgeAPIConfigError):                # not async
            class SyncHandler(WebSocketController):
                prefix = "/a"

                @event("x")
                def x(self) -> None: ...

        with pytest.raises(ForgeAPIConfigError):                # two handlers for one event
            class TwoHandlers(WebSocketController):
                prefix = "/b"

                @event("x")
                async def first(self) -> None: ...

                @event("x")
                async def second(self) -> None: ...

        with pytest.raises(ForgeAPIConfigError):                # a second plain parameter: where would the data go?
            class TwoData(WebSocketController):
                prefix = "/c"

                @event("x")
                async def x(self, data: MessageIn, extra: int) -> None: ...

        with pytest.raises(ForgeAPIConfigError):                # on_connect has no message data
            class PlainOnConnect(WebSocketController):
                prefix = "/d"

                async def on_connect(self, data: MessageIn) -> None: ...


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------

class TestPolicies:
    def test_denied_authorize_becomes_an_error_and_the_socket_stays_open(self, sign_in):
        sign_in(7)

        class DeleteController(WebSocketController):
            prefix = "/delete"

            @event("delete")
            async def delete(self, user: CurrentUser) -> None:
                await gate.authorize(user, "delete")        # no policy registered: denied
                await self.send("deleted")

            @event("ping")
            async def ping(self) -> None:
                await self.send("pong")

        with connect(DeleteController) as ws:
            ws.send_json({"type": "delete"})
            error = ws.receive_json()
            assert error["data"] == {"code": "http_403", "detail": "This action is unauthorized."}
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"

    def test_allowed_authorize_lets_the_handler_continue(self, sign_in, monkeypatch):
        sign_in(7)

        class Doc:
            pass

        class DocPolicy(Policy):
            async def read(self, user, doc) -> bool:
                return doc is not None and user.id == 7

        monkeypatch.setitem(gate._policies, Doc, DocPolicy)

        class ReadController(WebSocketController):
            prefix = "/read"

            @event("read")
            async def read(self, user: CurrentUser) -> None:
                await gate.authorize(user, "read", Doc())
                await self.send("ok")

        with connect(ReadController) as ws:
            ws.send_json({"type": "read"})
            assert ws.receive_json()["type"] == "ok"


# ---------------------------------------------------------------------------
# Origin check
# ---------------------------------------------------------------------------

class TestOrigin:
    @pytest.fixture
    def controller(self):
        class SecureController(WebSocketController):
            prefix = "/secure"
            allowed_origins = ["https://app.example"]

            async def on_connect(self) -> None:
                await self.send("welcome")

        return SecureController

    def test_foreign_origin_is_refused_before_accept(self, controller):
        # the socket is closed before accept(): the handshake never completes
        with pytest.raises(WebSocketDisconnect) as exc:
            with connect(controller, headers={"origin": "https://evil.example"}):
                pass
        assert exc.value.code == 4403

    def test_allowed_origin_connects(self, controller):
        with connect(controller, headers={"origin": "https://app.example"}) as ws:
            assert ws.receive_json()["type"] == "welcome"

    def test_client_without_origin_connects(self, controller):
        # not a browser: browsers always send Origin
        with connect(controller) as ws:
            assert ws.receive_json()["type"] == "welcome"
