"""The bridge hook does nothing inside a DragonOS lane: a lane's questions travel through the lane."""
import io

from dragonos.bridge import hook


def test_hook_exits_quietly_inside_a_lane(monkeypatch, capsys):
    monkeypatch.setenv("DRAGONOS_LANE", "X-1")
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    calls = []
    monkeypatch.setattr(hook, "forward", lambda *a, **k: calls.append(a) or "{}")
    assert hook.main() == 0
    assert calls == []
    assert capsys.readouterr().out == ""


def test_hook_forwards_outside_a_lane(monkeypatch, capsys):
    monkeypatch.delenv("DRAGONOS_LANE", raising=False)
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO('{"hook_event_name": "Stop"}'))
    monkeypatch.setattr(hook, "forward", lambda raw, url, timeout: '{"decision": "block"}')
    assert hook.main() == 0
    assert capsys.readouterr().out == '{"decision": "block"}'
