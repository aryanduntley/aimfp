"""
AIMFP Helper Functions - Project DB guard for merges

Keeps main's project.db safe while merge_worker_branch lets git rewrite it.

The 2026-11-13 incident (docs/issues/2026-11-13-merge-worker-branch-empties-project-db.md):
git replaces project.db by unlink + O_CREAT|O_EXCL during checkout/merge. A watchdog
lookup opened the path inside that window and created an empty WAL database, git failed
with 'File exists', and the merge carried on with the empty file. The pre-apply backup was
a raw file copy taken after the damage, so "restored from backup" restored the empty file.

What this module provides, in the order merge_worker_branch uses it:
  1. _effect_take_merge_backup   consistent copy via SQLite's backup API (includes WAL
                                 content), verified, kept in <project folder>/backups/
  2. _effect_pause_watchdog      stop the watchdog subprocess for the git phase
  3. _effect_probe_exclusive     prove no other connection holds the DB before git runs
  4. _effect_restore_db          write content back THROUGH SQLite (never a file copy over
                                 a live WAL database)
  5. _effect_db_snapshot +       integrity, core tables and row counts, compared with the
     snapshot_problems           pre-merge snapshot
  6. _effect_resume_watchdog     restart it if it was running
"""

import os
import re
import signal
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from ..utils import _open_connection, get_aimfp_project_dir


# Tables every real project.db has; an empty or foreign file lacks them.
CORE_TABLES: Tuple[str, ...] = ("files", "functions", "notes", "tasks")

# Tables whose row counts must survive the git phase unchanged.
COUNT_TABLES: Tuple[str, ...] = (
    "files", "functions", "types", "interactions", "notes",
    "completion_path", "milestones", "tasks", "items",
)

MERGE_BACKUP_PREFIX = "pre-merge-"
MERGE_BACKUPS_KEPT = 5
EXCLUSIVE_PROBE_SECONDS = 10.0


# ============================================================================
# Pure
# ============================================================================

def merge_backup_name(branch: str, stamp: str) -> str:
    """Pure: file name for a pre-merge backup: pre-merge-<stamp>-<safe branch>.db."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", branch or "branch").strip("_") or "branch"
    return f"{MERGE_BACKUP_PREFIX}{stamp}-{safe}.db"


def snapshot_problems(
    snapshot: Dict[str, Any],
    expected_counts: Optional[Dict[str, int]] = None,
) -> Tuple[str, ...]:
    """
    Pure: everything wrong with a DB snapshot, as readable strings (empty = healthy).

    Checks the open succeeded, integrity is 'ok', no core table is missing, and (when
    expected_counts is given) every counted table has exactly the expected row count.
    """
    if snapshot.get("error"):
        return (f"could not read the database: {snapshot['error']}",)
    problems = []
    if snapshot.get("integrity") != "ok":
        problems.append(f"integrity check failed: {snapshot.get('integrity')}")
    missing = snapshot.get("missing_tables") or ()
    if missing:
        problems.append(f"core tables missing: {', '.join(missing)}")
    if expected_counts is not None:
        counts = snapshot.get("counts") or {}
        for table, want in sorted(expected_counts.items()):
            have = counts.get(table)
            if have != want:
                problems.append(f"{table}: {have} rows, expected {want}")
    return tuple(problems)


# ============================================================================
# Effects: snapshot, backup, restore
# ============================================================================

def _effect_db_snapshot(db_path: str) -> Dict[str, Any]:
    """
    Effect: read-only health snapshot of a SQLite DB.

    Returns {integrity, missing_tables, counts, size} or {error} when it cannot be opened.
    Reads through SQLite, so committed pages still in -wal are included.
    """
    if not os.path.isfile(db_path):
        return {"error": f"{db_path} does not exist"}
    try:
        conn = _open_connection(db_path, readonly=True)
    except sqlite3.Error as e:
        return {"error": str(e)}
    try:
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM \"{t}\"").fetchone()[0]
                  for t in COUNT_TABLES if t in present}
        return {
            "integrity": integrity,
            "missing_tables": tuple(t for t in CORE_TABLES if t not in present),
            "counts": counts,
            "size": os.path.getsize(db_path),
        }
    except sqlite3.Error as e:
        return {"error": str(e)}
    finally:
        conn.close()


def _effect_backup_db(src_path: str, dest_path: str) -> None:
    """
    Effect: consistent copy of src_path into dest_path with SQLite's backup API.

    Unlike a file copy this includes committed pages still in src's -wal file and never
    copies a half-written page. dest_path is overwritten. Raises sqlite3.Error on failure.
    """
    src = _open_connection(src_path, readonly=True)
    try:
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _effect_restore_db(backup_path: str, db_path: str) -> None:
    """
    Effect: write backup_path's content into db_path through SQLite's backup API.

    Never a file copy: copying over a WAL database lets stale -wal pages be replayed onto
    the restored file. db_path may be missing or a damaged/empty file (git left it behind);
    restoring is building the database, so the opener may create it.
    """
    src = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
    try:
        dest = _open_connection(db_path, create=True)
        try:
            src.backup(dest)
        finally:
            dest.close()
    finally:
        src.close()


def _effect_rotate_merge_backups(backups_dir: str, keep: int = MERGE_BACKUPS_KEPT) -> Tuple[str, ...]:
    """Effect: delete all but the newest `keep` pre-merge backups; return the deleted names."""
    names = sorted(n for n in os.listdir(backups_dir)
                   if n.startswith(MERGE_BACKUP_PREFIX) and n.endswith(".db"))
    doomed = tuple(names[:-keep]) if keep > 0 else tuple(names)
    for name in doomed:
        try:
            os.remove(os.path.join(backups_dir, name))
        except OSError:
            pass
    return doomed


def _effect_take_merge_backup(project_root: str, db_path: str, branch: str) -> Dict[str, Any]:
    """
    Effect: verified pre-merge backup of main's project.db, before any git step.

    Written to <project folder>/backups/pre-merge-<stamp>-<branch>.db (gitignored, not
    /tmp) with the backup API, then checked: readable, integrity ok, core tables present.
    Older pre-merge backups beyond MERGE_BACKUPS_KEPT are rotated away.

    Returns {path, snapshot, rotated} or {error} (the merge must not proceed on error:
    either the live DB is already unhealthy or the backup could not be trusted).
    """
    live = _effect_db_snapshot(db_path)
    live_problems = snapshot_problems(live)
    if live_problems:
        return {"error": "main's project.db is not healthy before the merge, nothing was "
                         f"changed: {'; '.join(live_problems)}"}

    backups_dir = os.path.join(get_aimfp_project_dir(project_root), "backups")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = os.path.join(backups_dir, merge_backup_name(branch, stamp))
    try:
        os.makedirs(backups_dir, exist_ok=True)
        _effect_backup_db(db_path, path)
    except (OSError, sqlite3.Error) as e:
        return {"error": f"could not back up project.db before the merge, nothing was changed: {e}"}

    snapshot = _effect_db_snapshot(path)
    problems = snapshot_problems(snapshot, live.get("counts"))
    if problems:
        return {"error": f"the pre-merge backup at {path} failed verification, nothing was "
                         f"changed: {'; '.join(problems)}"}
    return {"path": path, "snapshot": snapshot, "rotated": _effect_rotate_merge_backups(backups_dir)}


# ============================================================================
# Effects: quiesce
# ============================================================================

def _effect_probe_exclusive(db_path: str, wait_seconds: float = EXCLUSIVE_PROBE_SECONDS) -> Optional[str]:
    """
    Effect: prove no other connection has project.db open; None when proven, else why not.

    Switching to journal_mode=DELETE needs exclusive access in WAL mode, and an EXCLUSIVE
    transaction in rollback mode admits no other reader or writer. Leaves the database in
    DELETE mode with its -wal/-shm sidecars gone, so git replaces a self-contained file;
    the next read-write open sets WAL again. Retries until wait_seconds pass (a stopped
    watchdog may take a moment to exit).
    """
    deadline = time.monotonic() + wait_seconds
    last = "unknown"
    while True:
        try:
            conn = sqlite3.connect(db_path, timeout=0.2, isolation_level=None)
        except sqlite3.Error as e:
            return f"could not open project.db: {e}"
        try:
            mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
            if mode == "delete":
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("ROLLBACK")
                return None
            last = f"journal mode stayed '{mode}'"
        except sqlite3.OperationalError as e:
            last = str(e)
        finally:
            conn.close()
        if time.monotonic() >= deadline:
            return (f"project.db is open in another connection ({last}). Close other AIMFP "
                    "sessions on this project (and anything else holding project.db), then "
                    "run the merge again. Nothing was changed.")
        time.sleep(0.1)


def _effect_pause_watchdog(project_root: str) -> bool:
    """
    Effect: stop this project's watchdog subprocess for the git phase; True if one was running.

    Its file events open project.db, and a git merge fires a burst of them at the moment
    git rewrites the file. Reminders are left untouched. The PID file is removed so a
    failed restart never looks like a running watchdog.
    """
    from ...watchdog.config import get_pid_path

    pid_path = get_pid_path(project_root)
    if not os.path.isfile(pid_path):
        return False
    try:
        with open(pid_path, "r") as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
        running = True
    except (ValueError, OSError):
        running = False  # stale PID file: nothing to stop or to restart
    try:
        os.remove(pid_path)
    except OSError:
        pass
    return running


def _effect_resume_watchdog(project_root: str) -> Dict[str, Any]:
    """Effect: restart the watchdog after the git phase; returns the start result."""
    from ..orchestrators.entry_points import _start_watchdog
    try:
        return _start_watchdog(project_root)
    except Exception as e:  # never let a restart failure mask the merge result
        return {"started": False, "confirmed": False, "error": str(e)}
