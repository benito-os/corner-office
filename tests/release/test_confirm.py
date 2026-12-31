"""The confirmation file (design section 3). The fixture holds the fields of the Phase 1 section D table as the Phase 6
design restates them (its section 3); the Phase 1 document itself is not in this repo."""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
from pathlib import Path

import pytest

from dragonos.release import build as rbuild
from dragonos.release import confirm
from tests.release import helpers as h

FIXTURE = Path(__file__).parent / "fixtures" / "confirmation-section-d.json"
AT = dt.datetime(2026, 11, 27, 12, 0, 0, 123456, tzinfo=dt.timezone.utc)
DIGEST = "e" * 64
# The confirmation folder is box-only (serve on the box writes it); its owner and mode checks refuse any Windows folder.
POSIX = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owners and modes (box-only folder)")


def _block():
    return rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs").block


def _data(**kw):
    d = confirm.confirmation(_block(), card_id="REL-dragonos-v0.18.0@bbbbbbb", digest=DIGEST, confirmed_at=AT,
                             owner="acme-labs", version="0.18.0")
    d.update(kw)
    return d


@pytest.fixture
def folders(tmp_path):
    root = tmp_path / "releases"
    (root / "dragonos").mkdir(parents=True)
    return root


def test_keys_and_forms_equal_the_section_d_fixture():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert confirm.form_problem(fixture) is None
    d = _data()
    assert list(d) == list(fixture) == list(confirm.FIELDS)
    assert confirm.form_problem(d) is None
    assert {k: type(v) for k, v in d.items()} == {k: type(v) for k, v in fixture.items()}
    assert (d["confirmed_at"], d["expires_at"]) == ("2026-11-27T12:00:00Z", "2026-11-27T16:00:00Z")
    assert d["repo"] == "acme-labs/dragonos" and d["hub"] == "owner" and d["written_by"] == "dragonos serve 0.18.0"


def test_form_checks_refuse_what_the_hook_refuses():
    assert confirm.form_problem(_data(schema=True)) == "schema is not the integer 1"
    assert confirm.form_problem(_data(tag_sha="B" * 40)) == "tag_sha is not 40 lower-case hex"
    assert confirm.form_problem(_data(expires_at="2026-11-28T12:00:01Z")) == "life over 24 hours"
    assert "keys differ" in confirm.form_problem({**_data(), "extra": 1})


def test_life_is_capped_at_24_hours():
    block = {**_block(), "confirm_hours": 99}
    d = confirm.confirmation(block, card_id="x", digest=DIGEST, confirmed_at=AT, owner="acme-labs", version="1")
    assert d["expires_at"] == "2026-11-28T12:00:00Z"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX modes")
def test_written_0644_under_umask_077_atomically(folders):
    old = os.umask(0o077)
    try:
        path = confirm.write(folders, "dragonos", "v0.18.0", _data())
    finally:
        os.umask(old)
    assert path == folders / "dragonos" / "v0.18.0.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert json.loads(path.read_text(encoding="utf-8")) == _data()
    assert [p.name for p in path.parent.iterdir()] == ["v0.18.0.json"]   # no temporary left
    newer = _data(confirmed_at="2026-11-27T13:00:00Z", expires_at="2026-11-27T17:00:00Z")
    confirm.write(folders, "dragonos", "v0.18.0", newer)                  # a newer confirm replaces the file
    assert json.loads(path.read_text(encoding="utf-8"))["confirmed_at"] == "2026-11-27T13:00:00Z"


def test_serve_creates_no_folder(tmp_path):
    with pytest.raises(confirm.ConfirmRefused, match="does not exist"):
        confirm.write(tmp_path / "nothing", "dragonos", "v0.18.0", _data())
    assert not (tmp_path / "nothing").exists()


@POSIX
def test_symlinked_or_foreign_owned_folder_is_refused(folders, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (folders / "linked").symlink_to(tmp_path / "elsewhere")
    assert "symlink" in confirm.folder_problem(folders, "linked")
    me = os.geteuid()
    assert confirm.folder_problem(folders, "dragonos", uid=me) is None
    if me == 0:   # root can make a folder another uid owns
        os.chown(folders / "dragonos", 54321, 54321)
        assert "owned by uid 54321" in confirm.folder_problem(folders, "dragonos", uid=0)
        assert confirm.folder_problem(folders, "dragonos", uid=54321) is None
    else:          # owned by this uid, which is neither root nor the uid serve says it is
        assert "owned by uid" in confirm.folder_problem(folders, "dragonos", uid=me + 1)
    assert "cannot name" in confirm.folder_problem(folders, "../x")


@POSIX
def test_unlink_and_sweep(folders):
    keep = confirm.write(folders, "dragonos", "v0.18.0", _data())
    stray = confirm.write(folders, "dragonos", "v0.18.1", _data(tag="v0.18.1"))
    (folders / "dragonos" / "v0.18.0.result").write_text("{}", encoding="utf-8")
    now = AT + dt.timedelta(hours=1)
    assert confirm.sweep(folders, {"dragonos"}, {str(keep)}, now) == [str(stray)]
    assert keep.exists() and (folders / "dragonos" / "v0.18.0.result").exists()
    assert confirm.sweep(folders, {"dragonos"}, {str(keep)}, AT + dt.timedelta(hours=5)) == [str(keep)]   # expired
    assert confirm.unlink(str(keep), folders) is False


@POSIX
def test_unlink_only_removes_files_under_the_confirm_dir(folders, tmp_path):
    outside = tmp_path / "elsewhere.json"
    outside.write_text("{}", encoding="utf-8")
    assert confirm.unlink(str(outside), folders) is False and outside.exists()
    deep = folders / "dragonos" / "sub"
    deep.mkdir()
    (deep / "x.json").write_text("{}", encoding="utf-8")
    assert confirm.unlink(str(deep / "x.json"), folders) is False
    mine = confirm.write(folders, "dragonos", "v0.18.0", _data())
    assert confirm.unlink(str(mine), folders) is True


@POSIX
def test_sweep_can_leave_an_expired_file_to_its_card(folders):
    keep = confirm.write(folders, "dragonos", "v0.18.0", _data())
    assert confirm.sweep(folders, {"dragonos"}, {str(keep)}, AT + dt.timedelta(hours=5), expire_kept=False) == []
    assert keep.exists()


def test_group_or_world_writable_folders_are_refused(folders):
    os.chmod(folders / "dragonos", 0o775)
    assert "writable by its group or others" in confirm.folder_problem(folders, "dragonos")
    os.chmod(folders / "dragonos", 0o755)
    os.chmod(folders, 0o757)
    assert "writable by its group or others" in confirm.folder_problem(folders, "dragonos")
