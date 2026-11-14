"""
AIMFP Database - Foundation Connection Layer

Single source of truth for ALL database operations in the AIMFP package.
Every module that needs database access imports from here.

Databases managed:
    1. aimfp_core.db        — Global read-only (directives, helpers, flows)
    2. project.db           — Per-project mutable (files, functions, tasks)
    3. user_preferences.db  — Per-project mutable (settings, preferences)
    4. user_directives.db   — Per-project optional (Use Case 2 automation)
    5. mcp_runtime.db       — Global mutable (MCP server runtime state)

DRY hierarchy position:
    database/connection.py  (THIS FILE — foundation, imported by everything)
        └── helpers/utils.py (re-exports for backward compatibility)
            └── helpers/{category}/_common.py (category re-exports)
                └── helpers/{category}/{file}.py (individual helpers)
        └── watchdog/ (imports directly)
        └── wrappers/ (imports directly)
        └── mcp_server/ (imports directly)

Design:
    - Pure functions for path resolution and data conversion
    - Effect functions (prefixed _effect_) for I/O operations
    - All connections use row_factory for dict-like access
    - Immutable result types (frozen dataclasses)
    - No OOP beyond frozen dataclasses
"""

import json
import os
import re
import sqlite3
import subprocess
from urllib.parse import quote
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple, Optional, List, Dict, Any, Final


# ============================================================================
# Global Constants
# ============================================================================

AIMFP_PROJECT_DIR: Final[str] = ".aimfp-project"

CORE_DB_NAME: Final[str] = "aimfp_core.db"
PROJECT_DB_NAME: Final[str] = "project.db"
USER_PREFERENCES_DB_NAME: Final[str] = "user_preferences.db"
USER_DIRECTIVES_DB_NAME: Final[str] = "user_directives.db"
MCP_RUNTIME_DB_NAME: Final[str] = "mcp_runtime.db"

# Busy timeout for every connection, in seconds. CPython's implicit default is
# 5.0; this is not a throughput setting. A 1000-row insert transaction against a
# real project.db measures ~0.003s, so contention DURATION is never what fails —
# what fails is a writer stalled mid-transaction (suspend/resume, IO storm) while
# a second process waits. 30s is ~10,000x the measured write and still short
# enough that a genuine deadlock surfaces as a debuggable "database is locked"
# inside an MCP client's patience window, rather than hanging the tool call.
# It costs nothing when uncontended: the busy handler only runs when blocked.
DEFAULT_BUSY_TIMEOUT: Final[float] = 30.0


# ============================================================================
# Project Root Cache (set once per server session)
# ============================================================================

_cached_project_root: Optional[str] = None


def set_project_root(project_root: str) -> None:
    """Effect: Cache the project root for the current server session."""
    global _cached_project_root
    _cached_project_root = project_root


def get_cached_project_root() -> str:
    """
    Get cached project root. Raises RuntimeError if not set.

    Called by helpers to resolve their database path without parameters.
    """
    if _cached_project_root is None:
        raise RuntimeError(
            "Project root not established. "
            "Call aimfp_init or aimfp_run first."
        )
    return _cached_project_root


def resolve_project_root() -> str:
    """
    Resolve project root: cache first, discovery fallback.

    Cascade:
        1. Return cached value if set
        2. Discover from .aimfp-project/project.db in cwd
        3. Raise RuntimeError if neither works

    Caches discovered value for subsequent calls.
    """
    if _cached_project_root is not None:
        return _cached_project_root
    discovered = _discover_project_root()
    if discovered is not None:
        set_project_root(discovered)
        return discovered
    raise RuntimeError(
        "Project root not established. "
        "Call aimfp_init or aimfp_run first."
    )


def clear_project_root_cache() -> None:
    """Effect: Clear the cache (for testing). Leaves the project-dir override alone."""
    global _cached_project_root
    _cached_project_root = None


# ============================================================================
# Project Folder Override (hook F — one slot per process)
# ============================================================================
#
# One root per process may keep its project databases under a folder other
# than .aimfp-project (svamanas keeps its own brain in .svamanas/brain). The
# slot lives in this process only — never an environment variable — so child
# processes (svamanas's per-project `python -m aimfp`) always see the default.
# Every other root resolves to .aimfp-project exactly as before.
#
# Set in-process by an embedder, or by `python -m aimfp --project-dir <rel>`
# for the folder the server starts in. While set, root discovery looks ONLY at
# the override root (see _discover_project_root).

@dataclass(frozen=True)
class ProjectDirOverride:
    """Immutable project-folder override: which root, and its relative folder."""
    root: str           # absolute root as given
    resolved_root: str  # realpath of root, for symlink-proof matching
    rel_path: str       # validated POSIX relative path, e.g. '.svamanas/brain'


_project_dir_override: Optional[ProjectDirOverride] = None


def normalize_project_dir_path(rel_path: str) -> str:
    """
    Pure: Validate and normalize a project-folder relative path.

    Accepts a single folder ('.svamanas-brain') or a subpath
    ('.svamanas/brain'). Backslashes are treated as separators and redundant
    '.' segments are dropped.

    Raises:
        ValueError: empty, '.', absolute, contains '..', or inside .git
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("project dir path must be a non-empty relative path")
    unified = rel_path.strip().replace('\\', '/')
    if unified.startswith('/') or re.match(r'^[A-Za-z]:', unified):
        raise ValueError(f"project dir path must be relative, got {rel_path!r}")
    parts = tuple(part for part in unified.split('/') if part not in ('', '.'))
    if not parts:
        raise ValueError(f"project dir path must name a folder, got {rel_path!r}")
    if '..' in parts:
        raise ValueError(f"project dir path must not contain '..', got {rel_path!r}")
    if parts[0] == '.git':
        raise ValueError(f"project dir path must not be inside .git, got {rel_path!r}")
    return '/'.join(parts)


def set_project_dir_override(project_root: str, rel_path: str) -> None:
    """
    Effect: Make ``project_root`` keep its project folder at ``rel_path``.

    One slot per process. Setting the same root and path again is a no-op;
    a different root or path while the slot is held raises, so a forgotten
    clear surfaces as an error instead of silently re-pointing a brain.
    clear_project_root_cache() does NOT clear this — call
    clear_project_dir_override().

    Raises:
        ValueError: invalid rel_path, or the slot is held by another root/path
    """
    global _project_dir_override
    normalized = normalize_project_dir_path(rel_path)
    root = os.path.abspath(project_root)
    resolved = os.path.realpath(root)
    current = _project_dir_override
    if current is not None:
        if current.resolved_root == resolved and current.rel_path == normalized:
            return
        raise ValueError(
            f"project dir override already set ({current.root} -> {current.rel_path}); "
            "call clear_project_dir_override() first"
        )
    _project_dir_override = ProjectDirOverride(
        root=root, resolved_root=resolved, rel_path=normalized
    )


def clear_project_dir_override() -> None:
    """Effect: Release the project-folder override slot. Safe when unset."""
    global _project_dir_override
    _project_dir_override = None


def get_project_dir_override() -> Optional[ProjectDirOverride]:
    """Effect: Read the current override slot (None when unset)."""
    return _project_dir_override


def _override_applies(project_root: str) -> bool:
    """Effect: True when ``project_root`` is the override root (symlinks resolved)."""
    current = _project_dir_override
    if current is None:
        return False
    root = str(project_root)
    if root == current.root or root == current.resolved_root:
        return True
    return os.path.realpath(root) == current.resolved_root


def get_project_dir_name(project_root: str) -> str:
    """
    Effect: The project folder RELATIVE to ``project_root``.

    '.aimfp-project' unless ``project_root`` holds the override slot. Use this
    where a relative path is needed (git paths, stored settings); use
    get_aimfp_project_dir for an absolute one.
    """
    if _override_applies(project_root):
        return _project_dir_override.rel_path
    return AIMFP_PROJECT_DIR


PROJECT_DIR_FLAG: Final[str] = "--project-dir"


def extract_project_dir_arg(argv: Tuple[str, ...]) -> Optional[str]:
    """
    Pure: The value of --project-dir in a CLI argv ('--project-dir X' or
    '--project-dir=X'), or None when the flag is absent.

    Raises:
        ValueError: the flag is given without a value
    """
    for index, arg in enumerate(argv):
        if arg.startswith(PROJECT_DIR_FLAG + "="):
            value = arg[len(PROJECT_DIR_FLAG) + 1:]
            if not value:
                raise ValueError(f"{PROJECT_DIR_FLAG} needs a relative path")
            return value
        if arg == PROJECT_DIR_FLAG:
            if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                raise ValueError(f"{PROJECT_DIR_FLAG} needs a relative path")
            return argv[index + 1]
    return None


def project_dir_cli_args(project_root: str) -> Tuple[str, ...]:
    """
    Effect: CLI args that carry this root's override into a child process.

    ('--project-dir', '<rel>') when ``project_root`` holds the slot, else ().
    The slot is never an environment variable, so a child AIMFP process (the
    watchdog daemon) only honours it when passed explicitly like this.
    """
    if _override_applies(project_root):
        return (PROJECT_DIR_FLAG, _project_dir_override.rel_path)
    return ()


def resolve_project_relative(project_root: str, configured: str) -> str:
    """
    Effect: Resolve a stored project-relative path to an absolute one.

    Settings written at init store the default folder literally
    (backup_path='.aimfp-project', log dirs '.aimfp-project/logs/...'). A
    value that is, or starts with, '.aimfp-project' is re-rooted onto this
    root's actual project folder, so an overridden root never recreates a stray
    .aimfp-project/. Absolute values are returned as given; anything else is
    joined to project_root.
    """
    if os.path.isabs(configured):
        return configured
    unified = configured.replace('\\', '/')
    if unified == AIMFP_PROJECT_DIR or unified.startswith(AIMFP_PROJECT_DIR + '/'):
        rest = unified[len(AIMFP_PROJECT_DIR):].lstrip('/')
        base = get_aimfp_project_dir(project_root)
        return os.path.join(base, rest) if rest else base
    return os.path.join(project_root, configured)


def _git_toplevel(start_dir: str) -> Optional[str]:
    """
    Effect: Return the git working-tree top-level for ``start_dir``, or None.

    Runs ``git rev-parse --show-toplevel``. For a linked git worktree this
    returns the WORKTREE's path (not the shared main checkout) — which is exactly
    what binds project.db to the worktree's own .aimfp-project copy. Returns None
    for non-git directories or when git is unavailable.

    Deliberately NOT ``--git-common-dir``: that maps every linked worktree back
    to the main repo (correct for a shared coordination DB, wrong for per-worker
    project.db). See docs/intercommaimfptools/WORKTREE-ISOLATION-BUG.md.
    """
    try:
        result = subprocess.run(
            ['git', 'rev-parse', '--show-toplevel'],
            cwd=start_dir,
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    top = result.stdout.strip()
    return top or None


def _has_project_db(root: str) -> bool:
    """Effect: True if ``root`` holds an initialized project folder with project.db."""
    aimfp_dir = Path(get_aimfp_project_dir(root))
    return aimfp_dir.is_dir() and os.path.exists(str(aimfp_dir / PROJECT_DB_NAME))


def _discovery_candidates(cwd: Path, toplevel: Optional[Path]) -> Tuple[Path, ...]:
    """
    Pure: Directories to probe for .aimfp-project, nearest first.

    Inside a git tree: CWD, then each parent up to and including the top-level.
    Outside git: CWD only. If CWD is somehow not under the reported top-level,
    probe CWD then the top-level.
    """
    if toplevel is None:
        return (cwd,)
    if not cwd.is_relative_to(toplevel):
        return (cwd, toplevel)
    depth = len(cwd.relative_to(toplevel).parts)
    return (cwd,) + tuple(cwd.parents)[:depth]


def _discover_project_root() -> Optional[str]:
    """
    Effect: Discover the LIVE project root from the server's CWD.

    NEAREST WINS: walks from CWD up to the git top-level (inclusive) and binds to
    the first directory holding .aimfp-project/project.db. A nested AIMFP project
    inside another AIMFP-tracked repo (outer/calc, both initialized, calc with no
    git repo of its own) therefore binds to calc — checking the top-level first
    silently bound it to outer's project.db.

    Worktree-aware: for a linked git worktree the top-level is the WORKTREE path
    (``git rev-parse --show-toplevel``), so the walk never leaves the worktree
    and a server launched inside it binds to the WORKTREE's own project.db — not
    the shared main checkout's (the worktree-isolation bug).

    Resolution order:
        1. CWD, then each parent up to the git top-level, first with project.db
        2. Outside git: CWD itself, if it holds project.db
        3. None (project not initialized)

    Returns the LIVE on-disk root, NOT the stored infrastructure.project_root
    (which may be an absolute path to a different checkout — that staleness is
    the bug). Callers that surface the stored value reconcile it to this live
    root (see aimfp_run -> _reconcile_stored_project_root).

    Does NOT walk above the git top-level — the MCP server is started in the
    project (or worktree) directory by the AI client.

    PROJECT-DIR OVERRIDE: while the slot is set (python -m aimfp --project-dir,
    or an embedder), ONLY the override root is probed — no walk, no fallback
    to a parent's .aimfp-project. A missing brain reads as not-initialized.
    """
    override = _project_dir_override
    if override is not None:
        return override.root if _has_project_db(override.root) else None
    cwd = Path.cwd().resolve()
    toplevel = _git_toplevel(str(cwd))
    candidates = _discovery_candidates(
        cwd, Path(toplevel).resolve() if toplevel is not None else None
    )
    return next(
        (str(candidate) for candidate in candidates if _has_project_db(str(candidate))),
        None,
    )


# ============================================================================
# Result Types (Immutable)
# ============================================================================

@dataclass(frozen=True)
class Result:
    """Generic immutable result type for operations."""
    success: bool
    data: Optional[Any] = None
    error: Optional[str] = None
    return_statements: Tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryResult:
    """Immutable result for database query operations."""
    success: bool
    rows: Tuple[Dict[str, Any], ...] = ()
    error: Optional[str] = None
    return_statements: Tuple[str, ...] = ()


@dataclass(frozen=True)
class SchemaResult:
    """Immutable result for schema introspection operations."""
    success: bool
    tables: Tuple[str, ...] = ()
    fields: Tuple[Dict[str, Any], ...] = ()
    error: Optional[str] = None


# ============================================================================
# Database Path Resolution — Global Databases
# ============================================================================

def _get_database_dir() -> str:
    """Pure: Get the directory containing global databases (src/aimfp/database/)."""
    return str(Path(__file__).parent)


def get_core_db_path() -> str:
    """Pure: Get absolute path to aimfp_core.db."""
    return str(Path(_get_database_dir()) / CORE_DB_NAME)


def get_mcp_runtime_db_path() -> str:
    """Pure: Get absolute path to mcp_runtime.db."""
    return str(Path(_get_database_dir()) / MCP_RUNTIME_DB_NAME)


# ============================================================================
# Database Path Resolution — Per-Project Databases
# ============================================================================

def get_aimfp_project_dir(project_root: str) -> str:
    """
    Effect: Absolute path to the project folder for ``project_root``.

    <root>/.aimfp-project, or <root>/<override> when this root holds the
    project-dir override slot. The ONE place a project folder path is built —
    never join AIMFP_PROJECT_DIR by hand.
    """
    return str(Path(project_root) / get_project_dir_name(project_root))


def get_project_db_path(project_root: str) -> str:
    """Effect: Get absolute path to project.db for a given project."""
    return str(Path(get_aimfp_project_dir(project_root)) / PROJECT_DB_NAME)


def get_user_preferences_db_path(project_root: str) -> str:
    """Effect: Get absolute path to user_preferences.db for a given project."""
    return str(Path(get_aimfp_project_dir(project_root)) / USER_PREFERENCES_DB_NAME)


def get_user_directives_db_path(project_root: str) -> str:
    """Effect: Get absolute path to user_directives.db for a given project."""
    return str(Path(get_aimfp_project_dir(project_root)) / USER_DIRECTIVES_DB_NAME)



def database_exists(db_path: str) -> bool:
    """Pure: Check if database file exists."""
    return os.path.exists(db_path)


# ============================================================================
# Connection Management
# ============================================================================

def _open_connection(
    db_path: str,
    *,
    timeout: float = DEFAULT_BUSY_TIMEOUT,
    readonly: bool = False,
    immutable: bool = False,
    create: bool = False,
) -> sqlite3.Connection:
    """
    Effect: Open database connection with row factory and performance pragmas.

    Row factory enables dict-like access to columns by name.

    Pragmas applied:
        - WAL journal mode: better concurrent read/write performance.
          PERSISTENT — this one is written into the database file header, and
          is the only pragma here that mutates the file. Skipped when readonly.
        - synchronous=NORMAL: safe with WAL, faster than FULL (per-connection)
        - temp_store=memory: temp tables in RAM instead of disk (per-connection)
        - cache_size=10000: ~40MB page cache, 10K × 4KB pages (per-connection)
        - foreign_keys=ON: enforce referential integrity (per-connection)

    The timeout is passed to sqlite3.connect rather than issued as a later
    PRAGMA busy_timeout, because connect() installs the busy handler before any
    pragma executes — including the journal_mode write, which itself needs a
    lock.

    readonly=True opens the file mode=ro and skips the journal_mode write, so
    reading a database never reconfigures it. Use it for probes that inspect a
    database they are not responsible for — notably a schema-version check on a
    database that has not been migrated yet, which must not rewrite the header
    of the thing it is only looking at.

    A read-write open NEVER creates a missing database unless create=True: it
    opens mode=rw, which raises sqlite3.OperationalError when the file is
    absent. Plain sqlite3.connect() would create the file and the journal_mode
    write would then stamp a 4096-byte, table-less WAL database there. That is
    how merge_worker_branch emptied a live project.db (2026-11-13): git
    unlinks and recreates the file during checkout/merge, a watchdog lookup
    opened the path inside that window and created an empty database, and git
    then failed with 'File exists', leaving the empty file behind. Only the
    code that builds a database from its schema (aimfp_init,
    create_state_database, user_directives init, the global mcp_runtime.db)
    passes create=True.

    readonly=True DOES NOT make a WAL-mode database openable on a read-only
    filesystem. WAL is recorded in the file header, so SQLite demands the -shm
    sidecar before any pragma runs and the open fails outright; skipping the
    pragma is too late to help. That case needs immutable.

    immutable=True implies readonly and additionally promises SQLite the file
    cannot change while open, so it skips the -shm sidecar entirely and reads
    the database with no locking at all. That is the ONLY way to open a
    WAL-mode database on a read-only filesystem, and it is how aimfp_core.db is
    opened: core.db ships inside the wheel and genuinely is immutable at
    runtime. NEVER pass it for a database anything might write — the promise is
    not checked, and a broken one yields stale or torn reads rather than an
    error. Attached databases do NOT inherit it (verified), so ATTACHing a live
    database to an immutable connection still reads fresh data.

    Caller is responsible for closing the connection.

    Args:
        db_path: Path to the database file
        timeout: Busy timeout in seconds (see DEFAULT_BUSY_TIMEOUT)
        readonly: Open mode=ro and leave the database's journal mode alone
        immutable: Open mode=ro&immutable=1 — read-only AND promised unchanging
        create: Read-write only. Create the file if missing (schema builders only)

    Returns:
        Open connection with sqlite3.Row row factory
    """
    read_only = readonly or immutable
    if read_only:
        flags = "mode=ro&immutable=1" if immutable else "mode=ro"
        conn = sqlite3.connect(
            f"file:{quote(db_path)}?{flags}", uri=True, timeout=timeout
        )
    else:
        flags = "mode=rwc" if create else "mode=rw"
        conn = sqlite3.connect(
            f"file:{quote(db_path)}?{flags}", uri=True, timeout=timeout
        )

    conn.row_factory = sqlite3.Row
    if not read_only:
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _close_connection(conn: sqlite3.Connection) -> None:
    """Effect: Close database connection safely."""
    if conn:
        conn.close()


# ============================================================================
# Convenience Connection Openers (per database)
# ============================================================================

def _open_core_connection() -> sqlite3.Connection:
    """
    Effect: Open connection to aimfp_core.db (global, read-only).

    Raises FileNotFoundError if database does not exist.
    """
    db_path = get_core_db_path()
    if not database_exists(db_path):
        raise FileNotFoundError(f"Core database not found: {db_path}")
    # immutable: core.db ships in the wheel, is never written at runtime, and
    # may sit on a read-only filesystem (root-owned site-packages, a read-only
    # container layer). Without this, a WAL-mode core.db fails to OPEN there —
    # not a lock error, a hard open failure — because SQLite needs the -shm
    # sidecar before any pragma runs.
    return _open_connection(db_path, immutable=True)


def _open_project_connection(project_root: str) -> sqlite3.Connection:
    """
    Effect: Open connection to project.db.

    Raises FileNotFoundError if database does not exist.
    """
    db_path = get_project_db_path(project_root)
    if not database_exists(db_path):
        raise FileNotFoundError(f"Project database not found: {db_path}")
    return _open_connection(db_path)


def _open_preferences_connection(project_root: str) -> sqlite3.Connection:
    """
    Effect: Open connection to user_preferences.db.

    Raises FileNotFoundError if database does not exist.
    """
    db_path = get_user_preferences_db_path(project_root)
    if not database_exists(db_path):
        raise FileNotFoundError(f"User preferences database not found: {db_path}")
    return _open_connection(db_path)


def _open_directives_connection(project_root: str) -> sqlite3.Connection:
    """
    Effect: Open connection to user_directives.db.

    Raises FileNotFoundError if database does not exist.
    """
    db_path = get_user_directives_db_path(project_root)
    if not database_exists(db_path):
        raise FileNotFoundError(f"User directives database not found: {db_path}")
    return _open_connection(db_path)


def _open_mcp_runtime_connection() -> sqlite3.Connection:
    """
    Effect: Open connection to mcp_runtime.db (global, mutable).

    Creates the database if it does not exist.
    """
    db_path = get_mcp_runtime_db_path()
    return _open_connection(db_path, create=True)



# ============================================================================
# Stateless Query Functions (open-close per call)
# ============================================================================

def _effect_query_one(
    db_path: str,
    sql: str,
    params: Tuple[Any, ...] = (),
) -> Optional[Dict[str, Any]]:
    """
    Effect: Execute a query and return the first row as a dict.

    Connection opened and closed per call, read-only: a lookup never writes
    the journal-mode header and never creates a missing database (raises
    sqlite3.OperationalError instead). Returns None if no rows.
    """
    conn = _open_connection(db_path, readonly=True)
    try:
        cursor = conn.execute(sql, params)
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _effect_query_all(
    db_path: str,
    sql: str,
    params: Tuple[Any, ...] = (),
) -> Tuple[Dict[str, Any], ...]:
    """
    Effect: Execute a query and return all rows as a tuple of dicts.

    Connection opened and closed per call, read-only (see _effect_query_one).
    """
    conn = _open_connection(db_path, readonly=True)
    try:
        cursor = conn.execute(sql, params)
        return tuple(dict(row) for row in cursor.fetchall())
    finally:
        conn.close()


def _effect_execute(
    db_path: str,
    sql: str,
    params: Tuple[Any, ...] = (),
) -> int:
    """
    Effect: Execute a write statement and return rows affected.

    Connection opened and closed per call. Auto-commits.
    """
    conn = _open_connection(db_path)
    try:
        cursor = conn.execute(sql, params)
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


# ============================================================================
# Row Conversion Utilities
# ============================================================================

def row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    """Pure: Convert SQLite Row to dict."""
    return dict(row)


def rows_to_tuple(rows: List[sqlite3.Row]) -> Tuple[Dict[str, Any], ...]:
    """Pure: Convert list of SQLite Rows to tuple of dicts."""
    return tuple(row_to_dict(row) for row in rows)


# ============================================================================
# JSON Parsing Utilities
# ============================================================================

def parse_json_field(value: Optional[str]) -> Optional[Any]:
    """Pure: Safely parse JSON field from database. Returns None on failure."""
    if value is None:
        return None
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return None


def decode_json_layers(value: Any, max_layers: int = 4) -> Any:
    """
    Pure: Peel JSON encoding off a value until it is no longer an encoded string.

    A JSON column written by json.dumps over an already-encoded string holds a
    JSON string that wraps JSON ('"[{\\"name\\": ...}]"'). Each layer is decoded
    while the value is a str that parses; a str that does not parse is plain
    text and is returned as-is.

    Args:
        value: Raw value (str from a column or caller, or an already-decoded value)
        max_layers: Cap on layers peeled, so pathological input cannot loop

    Returns:
        The innermost decoded value
    """
    current = value
    for _ in range(max_layers):
        if not isinstance(current, str):
            return current
        try:
            current = json.loads(current)
        except (json.JSONDecodeError, TypeError, ValueError):
            return current
    return current


def encode_json_field(value: Any) -> Optional[str]:
    """
    Pure: Serialize a value for a JSON column exactly once.

    Callers pass lists/dicts, or strings they already encoded (an MCP client
    echoing a stored value, a model passing JSON text). Strings are decoded first
    (decode_json_layers), so the column never holds JSON wrapped in a JSON string.
    A decoded null is stored as SQL NULL, so completeness gates still see it.

    Args:
        value: List, dict, scalar, pre-encoded JSON string, or None

    Returns:
        JSON text, or None when the value is absent
    """
    decoded = decode_json_layers(value)
    if decoded is None:
        return None
    return json.dumps(decoded)


def json_to_tuple(value: Optional[str]) -> Tuple[Any, ...]:
    """Pure: Parse JSON array field to tuple. Returns empty tuple on failure."""
    parsed = parse_json_field(value)
    if isinstance(parsed, list):
        return tuple(parsed)
    return ()


# ============================================================================
# Schema Introspection Utilities
# ============================================================================

def _get_table_names(conn: sqlite3.Connection) -> Tuple[str, ...]:
    """Effect: Get all table names from database."""
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    return tuple(row['name'] for row in cursor.fetchall())


def _get_table_info(conn: sqlite3.Connection, table_name: str) -> Tuple[Dict[str, Any], ...]:
    """Effect: Get column info for a table using PRAGMA table_info."""
    cursor = conn.execute(f"PRAGMA table_info({table_name})")
    return tuple(
        {
            'cid': row['cid'],
            'name': row['name'],
            'type': row['type'],
            'notnull': bool(row['notnull']),
            'default_value': row['dflt_value'],
            'is_primary_key': bool(row['pk'])
        }
        for row in cursor.fetchall()
    )


def _get_table_sql(conn: sqlite3.Connection, table_name: str) -> Optional[str]:
    """Effect: Get CREATE TABLE SQL statement for a table."""
    cursor = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,)
    )
    row = cursor.fetchone()
    return row['sql'] if row else None


def _parse_check_constraint(sql: str, field_name: str) -> Optional[Tuple[str, ...]]:
    """
    Pure: Parse CHECK constraint values from CREATE TABLE SQL.

    Extracts values from CHECK (field IN ('val1', 'val2', ...)) patterns.
    SQL line comments are stripped first: sqlite_master keeps them verbatim,
    and a ')' inside one (user_directives notes.note_type has several) ended
    the value list early, so the whole match failed.
    """
    uncommented = re.sub(r"--[^\n]*", "", sql)
    pattern = rf"CHECK\s*\(\s*{re.escape(field_name)}\s+IN\s*\(([^)]+)\)\s*\)"
    match = re.search(pattern, uncommented, re.IGNORECASE)
    if not match:
        return None
    values_str = match.group(1)
    values = re.findall(r"['\"]([^'\"]+)['\"]", values_str)
    return tuple(values) if values else None


# ============================================================================
# Return Statements Fetcher
# ============================================================================

def get_return_statements(helper_name: str) -> Tuple[str, ...]:
    """
    Fetch return statements for a helper from core database,
    automatically merging with custom user-defined return statements
    when a project is initialized (cached project root available).

    Return statements are forward-thinking guidance for AI,
    providing next steps and context after a helper executes.
    Returns empty tuple on any error (graceful degradation).

    Args:
        helper_name: Name of the helper function

    Returns:
        Tuple of return statement strings (core + custom if project active)
    """
    # Fetch core return statements from aimfp_core.db
    core_stmts: Tuple[str, ...] = ()
    try:
        core_db = get_core_db_path()
        if not database_exists(core_db):
            return ()

        # _open_core_connection, not _open_connection: this runs on EVERY tool
        # call, and a read-write open would rewrite core.db's journal mode into
        # the header of an artifact that ships read-only in the wheel.
        conn = _open_core_connection()
        try:
            cursor = conn.execute(
                "SELECT return_statements FROM helper_functions WHERE name = ?",
                (helper_name,)
            )
            row = cursor.fetchone()
            if row is not None:
                return_statements_json = row['return_statements']
                if return_statements_json is not None:
                    if isinstance(return_statements_json, str):
                        statements = json.loads(return_statements_json)
                    else:
                        statements = return_statements_json
                    if isinstance(statements, list):
                        core_stmts = tuple(statements)
        finally:
            conn.close()
    except Exception:
        pass

    # Merge custom return statements from user_preferences.db if project is active
    try:
        prefs_db = get_user_preferences_db_path(_cached_project_root)
        if _cached_project_root and prefs_db and os.path.exists(prefs_db):
            prefs_conn = _open_connection(prefs_db)
            try:
                cursor = prefs_conn.execute(
                    "SELECT statement FROM custom_return_statements "
                    "WHERE helper_name = ? AND active = 1 ORDER BY id",
                    (helper_name,)
                )
                custom_rows = cursor.fetchall()
                custom_stmts = tuple(row['statement'] for row in custom_rows)
                return core_stmts + custom_stmts
            finally:
                prefs_conn.close()
    except Exception:
        pass

    return core_stmts
