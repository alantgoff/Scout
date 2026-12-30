"""The Mac app's server side: prepare a workspace, then run the UI in it.

Scout.app (macos/Scout.swift) is a window around the same Streamlit UI that
`./start` serves. The bundle is read-only and signed, while Scout keeps its
.env, thesis and seeds beside its own code. So the code is copied out of the
bundle into ~/Library/Application Support/Scout and run from there:

  scout/, .streamlit/          the app's: replaced whenever the build changes
  thesis.yaml, seeds.yaml,
  theses/, .env                the user's: created once, never overwritten

The database stays at ~/.scout/scout.db, shared with a checkout run by
`./start`, and is backed up before a new build first opens it.

    python -m scout.desktop --port 8511
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent.parent
CODE = ("scout", ".streamlit")
SEEDED = ("thesis.yaml", "seeds.yaml", "theses")
STAMP = "BUILD"
KEEP_BACKUPS = 3


def workspace_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "Scout"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def is_new_build(bundle: Path, workspace: Path) -> bool:
    build = _read(bundle / STAMP)
    return not build or build != _read(workspace / STAMP)


def prepare(bundle: Path, workspace: Path) -> None:
    """Bring the workspace up to this build without touching what is the
    user's. The stamp is written last, so an interrupted copy is redone."""
    workspace.mkdir(parents=True, exist_ok=True)
    if is_new_build(bundle, workspace):
        for name in CODE:
            staged = workspace / f".{name}.new"
            shutil.rmtree(staged, ignore_errors=True)
            shutil.copytree(bundle / name, staged,
                            ignore=shutil.ignore_patterns("__pycache__", "secrets.toml"))
            shutil.rmtree(workspace / name, ignore_errors=True)
            staged.rename(workspace / name)
    for name in SEEDED:
        src, dest = bundle / name, workspace / name
        if dest.exists() or not src.exists():
            continue
        if src.is_dir():
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
    env_file = workspace / ".env"
    if not env_file.exists():
        env_file.touch(mode=0o600)
        env_file.write_text((bundle / ".env.example").read_text(encoding="utf-8"),
                            encoding="utf-8")


def mark_ready(bundle: Path, workspace: Path) -> None:
    (workspace / STAMP).write_text(_read(bundle / STAMP), encoding="utf-8")


def backup_db(db_path: Path) -> Path | None:
    """Copy the database aside before a different build opens it. Uses
    SQLite's own backup, which is safe while another Scout has it open."""
    if not db_path.exists():
        return None
    folder = db_path.parent / "backups"
    folder.mkdir(exist_ok=True)
    dest = folder / f"scout-{datetime.now():%Y%m%d-%H%M%S}.db"
    source = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    target = sqlite3.connect(dest)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    for old in sorted(folder.glob("scout-*.db"))[:-KEEP_BACKUPS]:
        old.unlink()
    return dest


def child_env() -> dict[str, str]:
    """The UI launches runs with `python -m scout.cli` from the workspace, so
    the bundle's copy of the code must not be on the path ahead of it."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


def seed_demo(workspace: Path, settings) -> None:
    """Sample startups on a first run, as ./start does: only into an empty
    database, and only without an Anthropic key (with one it costs money)."""
    from scout.store import Store

    if settings.anthropic_api_key:
        return
    store = Store(settings.db_path)
    if store.db["leads"].exists() and store.db["leads"].count:
        return
    subprocess.run([sys.executable, "-m", "scout.cli", "demo"], cwd=workspace,
                   env=child_env(), check=False)


def serve(workspace: Path, port: int) -> int:
    """Run the UI until it exits, we are told to stop, or the app that
    started us is gone (a crash or force quit must not leave a server)."""
    parent = os.getppid()
    proc = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", str(workspace / "scout" / "ui.py"),
         "--server.address", "127.0.0.1", "--server.port", str(port),
         "--server.headless", "true", "--server.fileWatcherType", "none"],
        cwd=workspace, env=child_env(),
    )
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while proc.poll() is None and not stopping and os.getppid() == parent:
        time.sleep(0.25)
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return 0
    return proc.returncode


def main() -> int:
    parser = argparse.ArgumentParser(prog="scout.desktop")
    parser.add_argument("--port", type=int, required=True)
    port = parser.parse_args().port

    workspace = workspace_dir()
    new_build = is_new_build(BUNDLE, workspace)
    prepare(BUNDLE, workspace)
    # Relative paths (cookies.json, out/) mean the workspace from here on.
    os.chdir(workspace)

    from scout.config import Settings

    settings = Settings(_env_file=workspace / ".env")
    if new_build:
        backup_db(Path(settings.db_path).expanduser())
        mark_ready(BUNDLE, workspace)
    seed_demo(workspace, settings)
    return serve(workspace, port)


if __name__ == "__main__":
    sys.exit(main())
