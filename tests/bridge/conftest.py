import json
import threading
import urllib.request

import pytest

from dragonos.bridge import stub_server
from dragonos.bridge.daemon import BridgeConfig, make_server

TOKEN = "test-token-123"
SECRET = "daemon-secret-for-tests-0123456789abcdef"
AUTH = {"X-DragonOS-Daemon": SECRET}


def http(method: str, url: str, body=None, timeout=30, headers=None, auth=True):
    """auth=True adds the daemon secret header (harmless on stub calls)."""
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(AUTH if auth else {}), **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


@pytest.fixture
def stub():
    srv, state = stub_server.make_server(port=0, token=TOKEN, live=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


@pytest.fixture
def bridge(stub):
    cfg = BridgeConfig(desk_url=stub.url, token=TOKEN, port=0, permission_wait=8, continue_wait=8, ask_wait=8, relay_wait=8, secret=SECRET)
    srv, state = make_server(cfg)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    state.url = f"http://127.0.0.1:{srv.server_address[1]}"
    state.port = srv.server_address[1]
    yield state
    srv.shutdown()

