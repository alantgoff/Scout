"""The Mac app's workspace: code follows the build, the user's files don't."""

import sqlite3

import pytest

from scout import desktop


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "bundle"
    (root / "scout").mkdir(parents=True)
    (root / "scout" / "ui.py").write_text("v1")
    (root / ".streamlit").mkdir()
    (root / ".streamlit" / "config.toml").write_text("")
    (root / "theses").mkdir()
    (root / "theses" / "a.yaml").write_text("id: a")
    (root / "thesis.yaml").write_text("id: shipped")
    (root / "seeds.yaml").write_text("")
    (root / ".env.example").write_text("ANTHROPIC_API_KEY=\n")
    (root / "BUILD").write_text("1")
    return root


def test_first_run_creates_a_private_workspace(bundle, tmp_path):
    ws = tmp_path / "ws"
    desktop.prepare(bundle, ws)
    assert (ws / "scout" / "ui.py").read_text() == "v1"
    assert (ws / "theses" / "a.yaml").exists()
    assert (ws / ".env").read_text() == "ANTHROPIC_API_KEY=\n"
    assert (ws / ".env").stat().st_mode & 0o077 == 0


def test_update_replaces_code_and_keeps_the_users_files(bundle, tmp_path):
    ws = tmp_path / "ws"
    desktop.prepare(bundle, ws)
    desktop.mark_ready(bundle, ws)
    assert not desktop.is_new_build(bundle, ws)
    (ws / ".env").write_text("ANTHROPIC_API_KEY=mine\n")
    (ws / "thesis.yaml").write_text("id: mine")
    (ws / "scout" / "removed.py").write_text("")

    (bundle / "scout" / "ui.py").write_text("v2")
    (bundle / "BUILD").write_text("2")
    assert desktop.is_new_build(bundle, ws)
    desktop.prepare(bundle, ws)

    assert (ws / "scout" / "ui.py").read_text() == "v2"
    assert not (ws / "scout" / "removed.py").exists()
    assert (ws / ".env").read_text() == "ANTHROPIC_API_KEY=mine\n"
    assert (ws / "thesis.yaml").read_text() == "id: mine"


def test_backup_copies_the_database_and_keeps_the_newest(tmp_path):
    db = tmp_path / "scout.db"
    assert desktop.backup_db(db) is None
    con = sqlite3.connect(db)
    con.execute("create table t (x)")
    con.execute("insert into t values (7)")
    con.commit()
    folder = tmp_path / "backups"
    folder.mkdir()
    for day in range(1, 6):
        (folder / f"scout-2020010{day}-000000.db").touch()

    dest = desktop.backup_db(db)

    assert sqlite3.connect(dest).execute("select x from t").fetchone() == (7,)
    kept = sorted(p.name for p in folder.iterdir())
    assert len(kept) == desktop.KEEP_BACKUPS and kept[-1] == dest.name
