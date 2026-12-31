import pytest

from lanehost.fake_box import FakeBox


@pytest.fixture
def fake_box():
    box = FakeBox().start()
    try:
        yield box
    finally:
        box.close()
