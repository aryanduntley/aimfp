"""
Regression tests for task 76: merge_worker_branch must never leave main's project.db
empty, damaged, or silently reset (docs/issues/2026-11-13-merge-worker-branch-empties-project-db.md).

Covers: verified pre-merge backup taken before any git step; uncommitted DB writes kept;
a failed git step on project.db aborts and restores (the incident's exact 'File exists'
shape); post-merge verification; the exclusive-access probe; the watchdog pause/resume;
apply refusing an unhealthy main DB; and the race against a concurrent read-write opener.
"""

import functools
import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from aimfp.helpers.changeset import merge as M
from aimfp.helpers.changeset import db_guard as G
from aimfp.helpers.changeset.apply import apply_state_changeset
from aimfp.helpers.changeset.merge import merge_worker_branch

from tests.test_changeset_orchestrator import (  # noqa: F401  (repo is a fixture)
    repo, _git, _main_branch, _commit, _conn, _seed_base,
)

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "src")


def _count(db, table):
    c = sqlite3.connect(db)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


def _merge_in_progress(root):
    return os.path.exists(os.path.join(root, ".git", "MERGE_HEAD"))


def _make_empty_wal_db(path):
    """What the incident left behind: a valid 4096-byte WAL database with no tables."""
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.close()


@pytest.fixture
def diverged(repo):
    """main + worker branch: worker adds a source file and a function row."""
    root, db = repo
    _seed_base(db)
    os.makedirs(os.path.join(root, "src"), exist_ok=True)
    with open(os.path.join(root, "src", "a.py"), "w") as f:
        f.write("def foo():\n    return 1\n")
    _commit(root, "base")

    _git(root, "checkout", "-qb", "aimfp-alice-001")
    with open(os.path.join(root, "src", "feature.py"), "w") as f:
        f.write("def bar():\n    return 2\n")
    c = _conn(db)
    c.execute("INSERT INTO functions (file_id,name,purpose) VALUES (1,'bar','bar')")
    c.commit(); c.close()
    _commit(root, "work")
    _git(root, "checkout", "-q", _main_branch(root))
    return root, db


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_snapshot_problems():
    healthy = {"integrity": "ok", "missing_tables": (), "counts": {"notes": 3}}
    assert G.snapshot_problems(healthy) == ()
    assert G.snapshot_problems(healthy, {"notes": 3}) == ()
    assert G.snapshot_problems(healthy, {"notes": 4}) == ("notes: 3 rows, expected 4",)
    empty = {"integrity": "ok", "missing_tables": ("files", "notes"), "counts": {}}
    assert "core tables missing: files, notes" in G.snapshot_problems(empty)
    assert G.snapshot_problems({"error": "boom"}) == ("could not read the database: boom",)


def test_merge_backup_name_is_filesystem_safe():
    assert G.merge_backup_name("aimfp-w1/final 001", "S") == "pre-merge-S-aimfp-w1_final_001.db"


# ---------------------------------------------------------------------------
# Backup + uncommitted writes
# ---------------------------------------------------------------------------

def test_backup_taken_first_and_uncommitted_writes_are_kept(diverged):
    root, db = diverged
    # A DB write on main that was never committed (the 2026-11-10 symptom lost these).
    c = _conn(db)
    c.execute("INSERT INTO notes (content, note_type) VALUES ('uncommitted note', 'info')")
    c.commit(); c.close()
    notes_before = _count(db, "notes")

    res = merge_worker_branch("aimfp-alice-001", worker_id="alice")
    assert res.success, res.error
    assert res.data["working_db_had_uncommitted_changes"] is True
    assert _count(db, "notes") == notes_before          # kept, not reset to HEAD
    names = {r[0] for r in _conn(db).execute("SELECT name FROM functions")}
    assert "bar" in names                                # changeset applied

    backup = res.data["merge_backup_path"]
    assert os.path.dirname(backup).endswith(os.path.join(".aimfp-project", "backups"))
    assert _count(backup, "notes") == notes_before       # pre-merge state
    assert "bar" not in {r[0] for r in _conn(backup).execute("SELECT name FROM functions")}


def test_merge_backups_rotate(diverged, monkeypatch):
    root, db = diverged
    backups = os.path.join(root, ".aimfp-project", "backups")
    os.makedirs(backups, exist_ok=True)
    for i in range(G.MERGE_BACKUPS_KEPT + 2):
        open(os.path.join(backups, f"pre-merge-2000010{i}T000000Z-old.db"), "w").close()
    res = merge_worker_branch("aimfp-alice-001")
    assert res.success, res.error
    kept = [n for n in os.listdir(backups) if n.startswith("pre-merge-")]
    assert len(kept) == G.MERGE_BACKUPS_KEPT
    assert os.path.basename(res.data["merge_backup_path"]) in kept


def test_unhealthy_main_db_refuses_before_anything(diverged):
    root, db = diverged
    _make_empty_wal_db(db)
    res = merge_worker_branch("aimfp-alice-001")
    assert not res.success
    assert "not healthy" in res.error
    assert not _merge_in_progress(root)
    assert not os.path.exists(os.path.join(root, "src", "feature.py"))


# ---------------------------------------------------------------------------
# Git failures and verification
# ---------------------------------------------------------------------------

def _git_failing_second_db_checkout(real_git, damage):
    """Wrap merge._git: the post-merge checkout of project.db fails like the incident."""
    state = {"db_checkouts": 0}

    def fake(project_root, args):
        if args[:1] == ["checkout"] and args[-1].endswith("project.db"):
            state["db_checkouts"] += 1
            if state["db_checkouts"] == 2:
                damage()
                return 255, "", "error: unable to create file .aimfp-project/project.db: File exists"
        return real_git(project_root, args)
    return fake


def test_failed_db_checkout_after_merge_aborts_and_restores(diverged, monkeypatch):
    """The incident: git's rewrite fails 'File exists' and leaves an empty WAL DB."""
    root, db = diverged
    notes, funcs = _count(db, "notes"), _count(db, "functions")
    monkeypatch.setattr(M, "_git", _git_failing_second_db_checkout(M._git, lambda: _make_empty_wal_db(db)))

    res = merge_worker_branch("aimfp-alice-001")
    assert not res.success
    assert "after the merge failed" in res.error and "restored" in res.error
    assert not _merge_in_progress(root)                  # source merge undone
    assert not os.path.exists(os.path.join(root, "src", "feature.py"))
    assert (_count(db, "notes"), _count(db, "functions")) == (notes, funcs)
    assert res.data["merge_backup_path"]


def test_post_merge_verification_failure_aborts_and_restores(diverged, monkeypatch):
    root, db = diverged
    funcs = _count(db, "functions")
    real_snapshot = M._effect_db_snapshot

    def lying_snapshot(path):
        snap = real_snapshot(path)
        return {**snap, "counts": {**snap["counts"], "notes": -1}}
    monkeypatch.setattr(M, "_effect_db_snapshot", lying_snapshot)

    res = merge_worker_branch("aimfp-alice-001")
    assert not res.success
    assert "failed verification after the source merge" in res.error
    assert not _merge_in_progress(root)
    assert _count(db, "functions") == funcs              # apply never ran


def test_on_conflict_abort_restores_db(repo, monkeypatch):
    root, db = repo
    _seed_base(db)
    with open(os.path.join(root, "f.txt"), "w") as f:
        f.write("base\n")
    _commit(root, "base")
    _git(root, "checkout", "-qb", "aimfp-bob-001")
    with open(os.path.join(root, "f.txt"), "w") as f:
        f.write("bob\n")
    _commit(root, "bob")
    _git(root, "checkout", "-q", _main_branch(root))
    with open(os.path.join(root, "f.txt"), "w") as f:
        f.write("main\n")
    c = _conn(db)
    c.execute("INSERT INTO notes (content, note_type) VALUES ('uncommitted', 'info')")
    c.commit(); c.close()
    _git(root, "add", "f.txt")
    _git(root, "commit", "-qm", "main side")   # DB note stays uncommitted
    notes = _count(db, "notes")

    res = merge_worker_branch("aimfp-bob-001", on_conflict="abort")
    assert not res.success and "on_conflict='abort'" in res.error
    assert not _merge_in_progress(root)
    assert _count(db, "notes") == notes


# ---------------------------------------------------------------------------
# Quiesce: exclusive access + watchdog
# ---------------------------------------------------------------------------

def test_open_connection_elsewhere_refuses_cleanly(diverged, monkeypatch):
    root, db = diverged
    monkeypatch.setattr(M, "_effect_probe_exclusive",
                        functools.partial(G._effect_probe_exclusive, wait_seconds=0.3))
    holder = sqlite3.connect(db)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("SELECT COUNT(*) FROM notes").fetchone()
    try:
        res = merge_worker_branch("aimfp-alice-001")
    finally:
        holder.close()
    assert not res.success
    assert "open in another connection" in res.error
    assert not _merge_in_progress(root)
    assert not os.path.exists(os.path.join(root, "src", "feature.py"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_watchdog_paused_for_git_phase_and_resumed(diverged, monkeypatch):
    root, _db = diverged
    from aimfp.watchdog.config import get_pid_path

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    pid_path = get_pid_path(root)
    os.makedirs(os.path.dirname(pid_path), exist_ok=True)
    with open(pid_path, "w") as f:
        f.write(str(sleeper.pid))
    resumed = []
    monkeypatch.setattr(M, "_effect_resume_watchdog", lambda r: resumed.append(r) or {})
    try:
        res = merge_worker_branch("aimfp-alice-001")
        assert res.success, res.error
        assert sleeper.wait(timeout=5) == -signal.SIGTERM
        assert resumed == [root]
        assert not os.path.exists(pid_path)
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_no_watchdog_means_no_resume(diverged, monkeypatch):
    resumed = []
    monkeypatch.setattr(M, "_effect_resume_watchdog", lambda r: resumed.append(r) or {})
    assert merge_worker_branch("aimfp-alice-001").success
    assert resumed == []


# ---------------------------------------------------------------------------
# apply_state_changeset on its own
# ---------------------------------------------------------------------------

def test_apply_refuses_unhealthy_main_db(diverged):
    root, db = diverged
    _make_empty_wal_db(db)
    size = os.path.getsize(db)
    res = apply_state_changeset({"provenance": {}, "entities": [], "references": []})
    assert not res.success and "not healthy" in res.error
    assert os.path.getsize(db) == size


def test_apply_backup_includes_wal_content(diverged):
    root, db = diverged
    keeper = sqlite3.connect(db)          # keeps the WAL from being checkpointed away
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    keeper.execute("INSERT INTO notes (content, note_type) VALUES ('only in wal', 'info')")
    keeper.commit()
    try:
        res = apply_state_changeset({"provenance": {}, "entities": [], "references": []})
        assert res.success, res.error
        assert _count(res.data["backup_path"], "notes") == _count(db, "notes")
    finally:
        keeper.close()


# ---------------------------------------------------------------------------
# The race (writeup Test 2) against the real merge
# ---------------------------------------------------------------------------

HAMMER = r"""
import sys, time
sys.path.insert(0, sys.argv[3])
from aimfp.database.connection import _open_connection
p, end = sys.argv[1], time.time() + float(sys.argv[2])
while time.time() < end:
    try:
        _open_connection(p).close()
    except Exception:
        pass
"""


def test_concurrent_opener_never_empties_main_db(diverged, tmp_path):
    """Whatever the interleaving, main's DB ends healthy with its rows: merged or refused."""
    root, db = diverged
    script = tmp_path / "hammer.py"
    script.write_text(HAMMER)
    notes, funcs = _count(db, "notes"), _count(db, "functions")

    hammer = subprocess.Popen([sys.executable, "-I", str(script), db, "8",
                               os.path.abspath(SRC_DIR)])
    try:
        time.sleep(0.3)
        res = merge_worker_branch("aimfp-alice-001")
    finally:
        hammer.kill()
        hammer.wait()

    assert G.snapshot_problems(G._effect_db_snapshot(db)) == ()
    assert _count(db, "notes") == notes
    if res.success:
        assert _count(db, "functions") == funcs + 1
    else:
        assert not _merge_in_progress(root)
        assert _count(db, "functions") == funcs
        assert "another process" in res.error or "open in another connection" in res.error
