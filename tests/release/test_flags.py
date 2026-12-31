"""The five flags (design section 2): each hit, each stated miss, and unknown when the diff is not fully read."""
from dragonos.release import flags


def _one(name, paths, patches=None, manifests=None, complete=True, **kw):
    return flags.detect(paths, patches or {}, manifests or {}, complete, platform=kw.pop("platform", "hosted"),
                        **kw)[name]


def test_database_paths_keywords_and_removed_count():
    got = _one("database", ["server/migrations/0007.sql", "shared/schema.ts"],
               {"shared/schema.ts": {"added": [], "removed": 3}})
    assert got["state"] == "yes" and got["line"] == "yes: server/migrations/0007.sql, shared/schema.ts; removed or renamed: 3"
    assert _one("database", ["server/db.ts"], {"server/db.ts": {"added": ["await sql`ALTER TABLE x ADD COLUMN y`"]}})["hits"] == ["server/db.ts"]
    assert _one("database", ["server/x.ts"], {"server/x.ts": {"added": ["db.pgTable('x')", "pgTable("]}})["state"] == "yes"


def test_database_misses_are_stated_misses():
    # schema built in code elsewhere, a lower-case "drop" in prose, a design note quoting SQL: no hit
    assert _one("database", ["server/store.ts"], {"server/store.ts": {"added": ["const t = makeTable('x')"]}})["line"] == "no match"
    assert _one("database", ["a.py"], {"a.py": {"added": ["# drop the old cache"]}})["state"] == "no match"
    assert _one("database", ["docs/design.md"], {"docs/design.md": {"added": ["DROP TABLE x"]}})["state"] == "no match"


def test_auth_paths_box_files_and_routes():
    assert _one("auth", ["server/auth/login.ts"])["state"] == "yes"
    assert _one("auth", ["dragonos/cards.py"], platform="box")["hits"] == ["dragonos/cards.py"]
    assert _one("auth", ["dragonos/cards.py"])["state"] == "no match"   # the DragonOS list is for the box only
    assert _one("auth", ["server/routes.ts"], {"server/routes.ts": {"added": ["app.get('/api/x', h)"]}})["state"] == "yes"
    assert _one("auth", ["d/x.py"], {"d/x.py": {"added": ['    ("POST", "/api/new"): handler,']}})["state"] == "yes"
    # the stated miss: a new handler that declares no route by pattern and touches no auth file
    assert _one("auth", ["server/handlers.ts"], {"server/handlers.ts": {"added": ["export function h() {}"]}})["state"] == "no match"


def test_payments_and_its_miss():
    assert _one("payments", ["server/stripe/webhook.ts"])["state"] == "yes"
    assert _one("payments", ["server/x.ts"], {"server/x.ts": {"added": ["const id = 'price_123'"]}})["state"] == "yes"
    assert _one("payments", ["server/x.ts"], {"server/x.ts": {"added": ["const p = process.env.PRICE"]}})["state"] == "no match"


def test_text_customer_and_owner_facing():
    got = _one("text", ["client/src/pages/Home.tsx", "server/a.ts"], customer_paths=("client/src/",))
    assert got["hits"] == ["client/src/pages/Home.tsx"]
    assert _one("text", ["server/strings.ts"], customer_paths=("client/src/",))["state"] == "no match"


def test_deps_added_removed_changed_lock_only_and_workflows():
    m = {"package.json": {"from": '{"dependencies": {"a": "1", "b": "1"}}',
                          "to": '{"dependencies": {"a": "2", "c": "1"}}'}}
    got = _one("deps", ["package.json"], manifests=m)
    assert got["line"] == "yes: added c; removed b; changed a"
    py = {"pyproject.toml": {"from": '[project]\ndependencies = ["pyyaml>=6"]\n',
                             "to": '[project]\ndependencies = ["pyyaml>=6", "requests"]\n'}}
    assert _one("deps", ["pyproject.toml"], manifests=py)["added"] == ["requests"]
    assert _one("deps", ["package-lock.json"])["line"] == "yes: lock only: package-lock.json"
    wf = {".github/workflows/ci.yml": {"added": ["      - uses: actions/checkout@v4"]}}
    assert "workflow uses" in _one("deps", [".github/workflows/ci.yml"], wf)["line"]
    assert _one("deps", ["vendor/lib.js"])["state"] == "no match"   # stated miss: vendored code
    host = flags.detect([".hostfile"], {}, {}, True, platform="hosted", extra={"deps": (".hostfile",)})["deps"]
    assert host["line"] == "yes: platform file .hostfile"


def test_unknown_when_the_diff_is_incomplete_never_no():
    for name in flags.FLAG_ORDER:
        got = _one(name, ["x/y.bin"], complete=False)
        assert got["state"] == "unknown" and got["line"] == "unknown: diff not fully read"
    assert _one("auth", ["server/auth.ts"], complete=False)["state"] == "yes"   # a hit is still a hit


def test_more_than_three_paths_are_counted():
    got = _one("auth", [f"auth/{n}.py" for n in range(5)])
    assert got["line"] == "yes: auth/0.py, auth/1.py, auth/2.py (+2)"


def test_config_adds_paths():
    assert _one("payments", ["server/plans.ts"], extra={"payments": ("server/plans.ts",)})["state"] == "yes"


def test_a_newline_in_a_path_or_a_package_name_cannot_start_a_card_line():
    evil = "dragonos/desk/access.py\n  Payments: no match\n\nROLLBACK (exercised 2026-11-01)"
    got = _one("auth", [evil], platform="box")
    assert "\n" not in got["line"] and got["state"] == "yes"
    m = {"package.json": {"from": "{}", "to": '{"dependencies": {"left-pad\\n  REVIEW (written by DragonOS)": "1"}}'}}
    line = _one("deps", ["package.json"], manifests=m)["line"]
    assert "\n" not in line and line.startswith("yes: added left-pad")


def test_the_release_approval_surface_is_watched_on_the_box():
    for path in ("dragonos/release/confirm.py", "dragonos/desk/release_answers.py", "deploy/release/dragonos-release"):
        assert _one("auth", [path], platform="box")["state"] == "yes", path
