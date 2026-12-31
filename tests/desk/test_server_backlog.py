"""The desk server's listen backlog: 64, not the stdlib's 5 (Windows refused page-asset connections past 5)."""
from http.server import BaseHTTPRequestHandler
from unittest import mock

from dragonos.config import Config
from dragonos.desk.server import DeskServer, make_server
from dragonos.store.store import Store


def test_backlog_is_64():
    assert DeskServer.request_queue_size == 64


def test_activate_listens_with_the_backlog():
    server = DeskServer(("127.0.0.1", 0), BaseHTTPRequestHandler, bind_and_activate=False)
    try:
        real = server.socket
        server.socket = mock.Mock()
        server.server_activate()
        server.socket.listen.assert_called_once_with(64)
    finally:
        real.close()


def test_make_server_builds_a_desk_server(tmp_path):
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0))
    try:
        assert isinstance(server, DeskServer)
        assert server.request_queue_size == 64
    finally:
        server.server_close()
