"""v0.13.1 Task 1 (L7-1): the SDK client's stderr ring and ``errtext``."""
from dragonos.lanes.errors import errtext
from dragonos.lanes.sdkopts import StderrRing, _sdk_factory


async def _allow(tool_name, tool_input, context):
    return None


def test_errtext_names_the_type():
    assert errtext(Exception("Control request timeout: initialize")) == \
        "Exception: Control request timeout: initialize"
    assert errtext(TimeoutError("slow")) == "TimeoutError: slow"


def test_errtext_empty_text_is_the_type_alone():
    assert errtext(TimeoutError()) == "TimeoutError"
    assert errtext(RuntimeError("")) == "RuntimeError"


def test_stderr_ring_keeps_the_last_lines():
    ring = StderrRing(maxlen=3)
    for n in range(5):
        ring(f"line {n}\n")
    assert ring.tail() == ["line 2", "line 3", "line 4"]
    assert ring.tail(2) == ["line 3", "line 4"]


def test_stderr_ring_default_holds_forty_and_tail_five():
    ring = StderrRing()
    for n in range(50):
        ring(f"l{n}")
    assert ring.tail() == [f"l{n}" for n in range(45, 50)]
    assert ring.tail(100) == [f"l{n}" for n in range(10, 50)]


def test_stderr_ring_skips_blank_lines_and_redacts_bearer_values():
    ring = StderrRing()
    ring("   \n")
    ring("")
    ring("auth failed: Authorization: Bearer abc.def.ghi")
    assert ring.tail() == ["auth failed: Authorization: Bearer ***"]


def test_stderr_ring_cuts_a_long_line():
    ring = StderrRing()
    ring("x" * 1000)
    assert len(ring.tail()[0]) <= 300


def test_sdk_factory_passes_the_ring_and_keeps_it_on_the_client(tmp_path):
    client = _sdk_factory({"cwd": tmp_path.as_posix()}, _allow)
    ring = client.stderr_ring
    assert isinstance(ring, StderrRing)
    assert client.options.stderr is ring
    ring("hello")
    assert client.stderr_ring.tail() == ["hello"]


def test_each_client_gets_its_own_ring(tmp_path):
    a = _sdk_factory({"cwd": tmp_path.as_posix()}, _allow)
    b = _sdk_factory({"cwd": tmp_path.as_posix()}, _allow)
    a.stderr_ring("only a")
    assert b.stderr_ring.tail() == []
