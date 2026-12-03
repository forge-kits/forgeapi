"""WebSocketController: event dispatch, errors, hooks, registry, broadcast, auth, policies, origin."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from pydantic import BaseModel
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from forgeapi.auth.guard import Guard
from forgeapi.auth.strategies.base import AuthStrategy
from forgeapi.exceptions import ForgeAPIConfigError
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
    def __init__(self, user_id):
        self.user_id = user_id

    async def authenticate(self, request):
        return self.user_id


class FakeUserModel:
    @staticmethod
    async def get_or_none(pk):
        return SimpleNamespace(id=pk)


def make_guard(user_id) -> Guard:
    return Guard("web", StubStrategy(user_id), user_model=FakeUserModel)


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
    def test_broadcast_reaches_every_connected_client(self):
        class RoomController(WebSocketController):
            prefix = "/room"

            async def on_connect(self) -> None:
                await self.send("welcome")      # sent after the connection is registered

            @event("say")
            async def say(self, data: MessageIn) -> None:
                await self.broadcast("said", {"text": data.text})

        client = make_client(RoomController)
        with client.websocket_connect("/room/ws") as a, client.websocket_connect("/room/ws") as b:
            assert a.receive_json()["type"] == "welcome"
            assert b.receive_json()["type"] == "welcome"
            a.send_json({"type": "say", "data": {"text": "hello"}})
            assert a.receive_json() == {"type": "said", "data": {"text": "hello"}}
            assert b.receive_json() == {"type": "said", "data": {"text": "hello"}}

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
# Auth, guards and policies
# ---------------------------------------------------------------------------

class TestAuth:
    def test_auth_user_is_self_user(self):
        CurrentUser = make_guard(7).current_user()

        class ChatController(WebSocketController):
            prefix = "/chat"
            auth = CurrentUser

            async def on_connect(self) -> None:
                await self.send("welcome", {"id": self.user.id})

        with connect(ChatController) as ws:
            assert ws.receive_json() == {"type": "welcome", "data": {"id": 7}}

    def test_anonymous_client_is_refused_before_accept(self):
        calls = []
        CurrentUser = make_guard(None).current_user()

        class ChatController(WebSocketController):
            prefix = "/chat"
            auth = CurrentUser

            async def on_connect(self) -> None:
                calls.append("connect")

        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(ChatController):
                pass
        assert exc.value.status_code == 401
        assert calls == []

    def test_guards_run_before_accept(self):
        CurrentUser = make_guard(None).current_user()

        class ChatController(WebSocketController):
            prefix = "/chat"
            guards = [CurrentUser]

        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(ChatController):
                pass
        assert exc.value.status_code == 401


class TestPolicies:
    def test_denied_authorize_becomes_an_error_and_the_socket_stays_open(self):
        class DeleteController(WebSocketController):
            prefix = "/delete"

            @event("delete")
            async def delete(self) -> None:
                await self.authorize("delete")        # no policy registered: denied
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

    def test_allowed_authorize_lets_the_handler_continue(self):
        class Doc:
            pass

        @gate.policy(Doc)
        class DocPolicy(Policy):
            async def read(self, user, doc) -> bool:
                return True

        class ReadController(WebSocketController):
            prefix = "/read"

            @event("read")
            async def read(self) -> None:
                await self.authorize("read", Doc())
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


# ---------------------------------------------------------------------------
# Mistakes are caught when the class is defined
# ---------------------------------------------------------------------------

class TestClassDefinitionErrors:
    def test_sync_handler_is_rejected(self):
        with pytest.raises(ForgeAPIConfigError):
            class BadController(WebSocketController):
                prefix = "/bad"

                @event("x")
                def x(self) -> None: ...

    def test_two_handlers_for_one_event_are_rejected(self):
        with pytest.raises(ForgeAPIConfigError):
            class BadController(WebSocketController):
                prefix = "/bad"

                @event("x")
                async def first(self) -> None: ...

                @event("x")
                async def second(self) -> None: ...

    def test_handler_with_two_parameters_is_rejected(self):
        with pytest.raises(ForgeAPIConfigError):
            class BadController(WebSocketController):
                prefix = "/bad"

                @event("x")
                async def x(self, data: MessageIn, extra: int) -> None: ...
