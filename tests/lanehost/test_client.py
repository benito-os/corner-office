import pytest

from dragonos.lanehost.client import BoxClient, BoxError, BoxRefused

from .fake_box import TOKEN


def test_bearer_and_json_headers(fake_box):
    fake_box.add_item("X-1")
    client = BoxClient(fake_box.url, TOKEN)
    assert client.put_lane("X-1", {"item_id": "X-1", "host": "laptop", "cwd": ""})["host"] \
        == "laptop"
    request = fake_box.requests[-1]
    assert request["method"] == "PUT" and request["path"] == "/api/lanes/X-1"
    assert request["headers"]["Authorization"] == "Bearer t-l"
    assert request["headers"]["Content-Type"] == "application/json"
    assert client.post_transcript("X-1", [{"kind": "text", "text": "hi"},
                                          {"kind": "delivery", "id": "a"}]) == 1
    assert client.item("X-1")["id"] == "X-1"
    assert client.projects() == []
    assert client.work(0) == []
    assert fake_box.requests[-1]["path"] == "/api/host/work"


def test_5xx_is_box_error_4xx_is_refused(fake_box):
    client = BoxClient(fake_box.url, TOKEN)
    with pytest.raises(BoxRefused) as refused:
        client.item("nope")
    assert refused.value.status == 404 and refused.value.body == {"error": "not found"}
    with pytest.raises(BoxRefused) as refused:
        BoxClient(fake_box.url, "wrong").work(0)
    assert refused.value.status == 401
    fake_box.down = True
    with pytest.raises(BoxError):
        client.work(0)
    fake_box.down = False
    fake_box.close()
    with pytest.raises(BoxError):   # nothing listening
        BoxClient(fake_box.url, TOKEN, timeout=2).work(0)


def test_fetch_backup_keeps_seven(fake_box, tmp_path):
    client = BoxClient(fake_box.url, TOKEN)
    dest = tmp_path / "backups"
    assert client.fetch_backup(dest) is None   # 404: the box has none yet
    days = [f"2026-10-{d:02d}" for d in range(20, 28)]
    for day in days:
        fake_box.backup = (day, f"db of {day}".encode())
        path = client.fetch_backup(dest)
        assert path == dest / f"store-{day}.db"
        assert path.read_bytes() == f"db of {day}".encode()
    names = sorted(p.name for p in dest.iterdir())
    assert names == [f"store-{day}.db" for day in days[1:]]


def test_fetch_backup_refuses_odd_filename(fake_box, tmp_path):
    client = BoxClient(fake_box.url, TOKEN)
    fake_box.backup = ("../../evil", b"x")
    with pytest.raises(BoxError):
        client.fetch_backup(tmp_path / "backups")
    assert not (tmp_path / "evil.db").exists()


def test_work_sends_capabilities_query(fake_box):
    client = BoxClient(fake_box.url, TOKEN)
    client.work(0)
    assert fake_box.requests[-1]["query"] == "wait=0"
    client.work(0, ["plotter", "browser"])
    assert fake_box.requests[-1]["query"] == "wait=0&caps=plotter,browser"
    client.work(0, [])
    assert fake_box.requests[-1]["query"] == "wait=0&caps="


def test_transcript_returns_the_reply_with_last_seq(fake_box):
    """D9: ``transcript`` hands back the box's reply; ``post_transcript`` keeps the count."""
    fake_box.add_item("X-1")
    client = BoxClient(fake_box.url, TOKEN)
    batch = [{"kind": "text", "text": "a", "run": "r1", "seq": 1},
             {"kind": "text", "text": "b", "run": "r1", "seq": 2}]
    assert client.transcript("X-1", batch) == {"appended": 2, "last_seq": {"r1": 2}}
    assert client.transcript("X-1", batch[:1]) == {"appended": 0, "last_seq": {"r1": 2}}
    assert client.post_transcript("X-1", [{"kind": "text", "text": "c", "run": "r1",
                                           "seq": 3}]) == 1
