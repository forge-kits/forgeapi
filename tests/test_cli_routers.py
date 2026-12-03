"""``forgeapi routers`` lists every controller route, WebSocket ones included."""
import sys

import pytest

from forgeapi.cli.commands.routers_cmd import RoutersCommand


def _forget_app_modules(monkeypatch=None):
    """Another test may have imported its own ``app`` package; this project needs a clean one."""
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    controllers = tmp_path / "app" / "controllers"
    controllers.mkdir(parents=True)
    (tmp_path / "app" / "__init__.py").touch()
    (controllers / "__init__.py").touch()
    _forget_app_modules()
    yield controllers
    _forget_app_modules()


def test_websocket_routes_are_listed_next_to_http_routes(project, capsys):
    # arrange: one HTTP controller and one WebSocket controller
    (project / "post_controller.py").write_text(
        "from forgeapi import Controller, route\n"
        "class PostController(Controller):\n"
        "    prefix = '/posts'\n"
        "    @route.get('/')\n"
        "    async def index(self): return []\n"
    )
    (project / "chat_controller.py").write_text(
        "from forgeapi import WebSocketController\n"
        "class ChatController(WebSocketController):\n"
        "    prefix = '/chat'\n"
    )

    # act
    RoutersCommand().handle("routers", [])

    # assert: both are there, the socket marked WS (this used to crash on its missing methods)
    out = capsys.readouterr().out
    assert "/api/v1/posts/" in out and "PostController.index" in out
    assert "WS" in out and "/api/v1/chat/ws" in out and "ChatController.serve" in out
    assert "Showing [2] routes" in out
