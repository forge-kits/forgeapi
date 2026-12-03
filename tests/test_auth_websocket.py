"""Auth on WebSocket routes: the guard dependencies must work without an HTTP ``Request``.

A WebSocket handshake is not a ``Request``: FastAPI only injects ``Request`` into HTTP routes.
The guard dependencies therefore ask for ``HTTPConnection`` (the base of both), and these tests
keep it that way.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, WebSocket
from starlette.testclient import TestClient, WebSocketDenialResponse

from forgeapi import Controller, route
from forgeapi.auth.guard import Guard
from forgeapi.auth.strategies.base import AuthStrategy


# ---------------------------------------------------------------------------
# Helpers: a strategy that returns whatever the test says, and a user model without a database
# ---------------------------------------------------------------------------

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


def connect(controller_cls, path: str):
    app = FastAPI()
    app.include_router(controller_cls().router)
    return TestClient(app).websocket_connect(path)


# ---------------------------------------------------------------------------
# current_user() as a handler parameter
# ---------------------------------------------------------------------------

class TestCurrentUserOnWebsocket:
    def test_valid_credentials_pass_the_user_to_the_handler(self):
        # arrange: a guard whose strategy recognises user 7
        CurrentUser = make_guard(7).current_user()

        class ChatController(Controller):
            @route.ws("/ws")
            async def stream(self, websocket: WebSocket, user: CurrentUser):
                await websocket.accept()
                await websocket.send_text(f"hello {user.id}")

        # act: open the socket
        with connect(ChatController, "/chats/ws") as ws:
            # assert: the handler got the real user
            assert ws.receive_text() == "hello 7"

    def test_missing_credentials_reject_the_handshake_with_401(self):
        # arrange: the strategy finds no credentials
        CurrentUser = make_guard(None).current_user()

        class ChatController(Controller):
            @route.ws("/ws")
            async def stream(self, websocket: WebSocket, user: CurrentUser):
                await websocket.accept()

        # act + assert: the handshake is refused, the same 401 an HTTP route would give
        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(ChatController, "/chats/ws"):
                pass
        assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# guards = [...] on the controller
# ---------------------------------------------------------------------------

class TestControllerGuardsOnWebsocket:
    def test_guard_lets_an_authenticated_client_in(self):
        CurrentUser = make_guard(1).current_user()

        class RoomController(Controller):
            guards = [CurrentUser]

            @route.ws("/ws")
            async def stream(self, websocket: WebSocket):
                await websocket.accept()
                await websocket.send_text("open")

        with connect(RoomController, "/rooms/ws") as ws:
            assert ws.receive_text() == "open"

    def test_guard_stops_an_anonymous_client_before_the_handler_runs(self):
        CurrentUser = make_guard(None).current_user()
        ran = []

        class RoomController(Controller):
            guards = [CurrentUser]

            @route.ws("/ws")
            async def stream(self, websocket: WebSocket):
                ran.append(True)
                await websocket.accept()

        with pytest.raises(WebSocketDenialResponse) as exc:
            with connect(RoomController, "/rooms/ws"):
                pass
        assert exc.value.status_code == 401
        assert ran == []          # the handler body never started


# ---------------------------------------------------------------------------
# optional_user()
# ---------------------------------------------------------------------------

class TestOptionalUserOnWebsocket:
    def test_anonymous_client_gets_none(self):
        OptionalUser = make_guard(None).optional_user()

        class FeedController(Controller):
            @route.ws("/ws")
            async def stream(self, websocket: WebSocket, user: OptionalUser):
                await websocket.accept()
                await websocket.send_text("anonymous" if user is None else "known")

        with connect(FeedController, "/feeds/ws") as ws:
            assert ws.receive_text() == "anonymous"

    def test_known_client_gets_the_user(self):
        OptionalUser = make_guard(3).optional_user()

        class FeedController(Controller):
            @route.ws("/ws")
            async def stream(self, websocket: WebSocket, user: OptionalUser):
                await websocket.accept()
                await websocket.send_text("anonymous" if user is None else f"user {user.id}")

        with connect(FeedController, "/feeds/ws") as ws:
            assert ws.receive_text() == "user 3"
