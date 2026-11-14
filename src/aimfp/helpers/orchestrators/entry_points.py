"""
AIMFP Helper Functions - Orchestrator Entry Points

Cross-database orchestrators that coordinate multiple databases.

Helpers in this file:
- aimfp_init: Phase 1 mechanical setup (creates directories, databases, templates)
- aimfp_status: Comprehensive project state assembly
- aimfp_run: Gateway orchestrator for every AI interaction
- aimfp_end: Session termination audit data gathering

These are the only helpers with target_database='multi_db'.
All operate across project.db, user_preferences.db, and core.db.
"""

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List

from ._common import (
    _open_connection,
    _open_project_connection,
    _open_directives_connection,
    get_project_db_path,
    get_user_preferences_db_path,
    get_user_directives_db_path,
    get_aimfp_project_dir,
    get_return_statements,
    database_exists,
    _get_table_names,
    row_to_dict,
    rows_to_tuple,
    Result,
    get_project_dir_name,
    PROJECT_DB_NAME,
    USER_PREFERENCES_DB_NAME,
    BLUEPRINT_FILENAME,
    BACKUPS_DIR_NAME,
    VALID_STATUS_TYPES,
    # Project root cache
    set_project_root,
    get_cached_project_root,
    resolve_project_root,
    _discover_project_root,
)

from ...watchdog.reminders import actionable_watchdog_view
from .backup import check_and_run_backup
from .notices import seed_acknowledged_notices
from .migration import _check_pending_migrations
from .status import get_open_work, get_project_status
from .status_payload import (
    TIER_DETAILED,
    TIER_QUICK,
    active_branches,
    annotate_recent_files,
    build_position,
    compact_history,
    compact_infrastructure,
    compact_migration,
    compact_project_metadata,
    compact_user_settings,
    drop_empty,
    focus_scope,
)
from ..project.structure_health import (
    collect_structure_health,
    compute_structure_gaps,
    focus_structure_gaps,
    query_structure_rows,
)
from ..shared.return_gates import gate_return_statements, section_return_statements
from ..project.metadata import (
    reconcile_stored_source_directory,
    root_rewrite_report,
    stored_root_mismatch,
)


def _reconcile_stored_project_root(project_root: str) -> Optional[Dict[str, Any]]:
    """
    Effect: Heal infrastructure.project_root to the LIVE resolved root, and say so.

    When the MCP server runs inside a linked git worktree, the committed
    project.db carries the main checkout's absolute path in
    infrastructure.project_root; a moved or copied project carries its old
    path. After resolution binds the server to the live root (see
    _discover_project_root), this rewrites the stored value so
    get_project_root()/aimfp_status report it and project.db is
    self-consistent. No-op when the values already match (the normal
    single-tree case); a symlink-only difference is normalized silently.
    Non-fatal on any error — tracking still works off the cached live root
    regardless of the stored value.

    Returns:
        root_rewrite_report {from, to, reason, original_exists} when a real
        move/copy/worktree difference was rewritten, else None
    """
    try:
        db_path = get_project_db_path(project_root)
        if not database_exists(db_path):
            return None
        # Read on a read-only connection first. The common case is a match,
        # and a no-op reconciliation must leave the database byte-identical —
        # the read-write opener writes journal_mode into the file header, which
        # would mutate a database this call has decided not to change.
        probe = _open_connection(db_path, readonly=True)
        try:
            row = probe.execute(
                "SELECT value FROM infrastructure WHERE type = 'project_root'"
            ).fetchone()
            stored = row[0] if row else None
        finally:
            probe.close()

        if stored is None or stored == project_root:
            return None

        report = (
            root_rewrite_report(stored, project_root)
            if stored_root_mismatch(stored, project_root) else None
        )

        conn = _open_connection(db_path)
        try:
            conn.execute(
                "UPDATE infrastructure SET value = ? WHERE type = 'project_root'",
                (project_root,)
            )
            conn.commit()
        finally:
            conn.close()
        return report
    except Exception:
        return None


def aimfp_init(project_root: str, init_git: bool = True) -> Result:
    """
    Phase 1 mechanical setup orchestrator for project initialization.

    Atomically creates directories, databases with schemas, and templates.
    No deep logic — pure mechanical operations. Cleans up on failure.

    Args:
        project_root: Absolute path to project root directory
        init_git: Run `git init` when no repo exists (default True — the MCP
            behavior). Embedding hosts pass False for throwaway projects
            where a git repo is unwanted; git_status reports 'skipped'.

    Returns:
        Result with data={
            success: bool,
            project_root: str,
            aimfp_dir: str,
            files_created: tuple,
            files_already_present: tuple,
            tables_created: {project_db: tuple, user_prefs_db: tuple},
            infrastructure_entries: int,
            next_phase: str
        }

    On error:
        Result with data={
            success: False,
            error: str,
            failed_step: int,
            cleanup_performed: bool
        }
    """
    aimfp_dir = get_aimfp_project_dir(project_root)
    project_db_path = get_project_db_path(project_root)
    prefs_db_path = get_user_preferences_db_path(project_root)
    blueprint_dest = os.path.join(aimfp_dir, BLUEPRINT_FILENAME)
    backups_dir = os.path.join(aimfp_dir, BACKUPS_DIR_NAME)
    gitkeep_path = os.path.join(backups_dir, ".gitkeep")
    step = 0
    pre_existing: frozenset = frozenset()

    from ...watchdog.config import (
        get_watchdogignore_path,
        DEFAULT_WATCHDOGIGNORE_CONTENT,
    )
    watchdogignore_path = get_watchdogignore_path(project_root)
    dir_name = get_project_dir_name(project_root)
    artifacts = (
        (f'{dir_name}/', aimfp_dir),
        (f'{dir_name}/{BACKUPS_DIR_NAME}/', backups_dir),
        (f'{dir_name}/{PROJECT_DB_NAME}', project_db_path),
        (f'{dir_name}/{USER_PREFERENCES_DB_NAME}', prefs_db_path),
        (f'{dir_name}/{BLUEPRINT_FILENAME}', blueprint_dest),
        ('.watchdogignore', watchdogignore_path),
    )

    try:
        # Step 1: Check if already initialized
        step = 1
        if database_exists(project_db_path):
            migration_data = _check_pending_migrations(project_root, get_project_dir_name(project_root))
            return Result(
                success=False,
                data={
                    'success': False,
                    'error': f"Project already initialized: {project_db_path} exists",
                    'failed_step': step,
                    'cleanup_performed': False,
                    'migration': migration_data,
                },
                error="Project already initialized",
            )

        # Snapshot what already exists so the report and failure cleanup only
        # ever claim (or remove) what this init actually wrote.
        pre_existing = _effect_snapshot_existing_paths(
            tuple(path for _, path in artifacts) + (gitkeep_path,)
        )

        # Step 2: Create directories
        step = 2
        os.makedirs(aimfp_dir, exist_ok=True)
        os.makedirs(backups_dir, exist_ok=True)

        # Step 2.5: Initialize Git repository if not present (non-blocking)
        git_dir = os.path.join(project_root, '.git')
        git_status = 'git_unavailable'
        if os.path.isdir(git_dir):
            git_status = 'pre_existing'
        elif not init_git:
            git_status = 'skipped'
        else:
            try:
                subprocess.run(
                    ['git', 'init'],
                    cwd=project_root,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                git_status = 'created'
            except (FileNotFoundError, subprocess.CalledProcessError,
                    subprocess.TimeoutExpired, OSError):
                git_status = 'git_unavailable'

        # Step 3: Copy ProjectBlueprint_template.md
        step = 3
        template_path = _get_template_path()
        if not os.path.isfile(template_path):
            raise FileNotFoundError(
                f"ProjectBlueprint template not found: {template_path}"
            )
        blueprint_pre_existing = blueprint_dest in pre_existing
        if not blueprint_pre_existing:
            shutil.copy2(template_path, blueprint_dest)

        # Step 4: Initialize project.db
        step = 4
        project_schema_path = _get_schema_path("project.sql")
        infra_sql_path = _get_initialization_path("standard_infrastructure.sql")

        conn = _open_connection(project_db_path, create=True)
        try:
            # Load and execute project schema
            with open(project_schema_path, 'r') as f:
                schema_sql = f.read()
            conn.executescript(schema_sql)

            # Load and execute standard infrastructure entries
            with open(infra_sql_path, 'r') as f:
                infra_sql = f.read()
            conn.executescript(infra_sql)

            # Populate project_root value in infrastructure
            conn.execute(
                "UPDATE infrastructure SET value = ? WHERE type = 'project_root'",
                (project_root,)
            )

            # Add init evolution note
            conn.execute(
                "INSERT INTO notes (content, note_type, source, directive_name, severity) "
                "VALUES (?, 'evolution', 'directive', 'aimfp_init', 'info')",
                ("ProjectBlueprint.md pre-existed at init and was left untouched. Review it "
                 "against the project with the user before relying on it."
                 if blueprint_pre_existing else
                 "ProjectBlueprint.md created at init. Needs to be populated with project "
                 "blueprint data by AI after discussing details of the project with user.",)
            )
            conn.commit()

            project_tables = _get_table_names(conn)
        finally:
            conn.close()

        # Step 5: Initialize user_preferences.db
        step = 5
        prefs_schema_path = _get_schema_path("user_preferences.sql")

        conn = _open_connection(prefs_db_path, create=True)
        try:
            with open(prefs_schema_path, 'r') as f:
                schema_sql = f.read()
            conn.executescript(schema_sql)

            # Insert default tracking_settings (all disabled)
            conn.executescript(
                """
                INSERT OR IGNORE INTO tracking_settings
                    (feature_name, enabled, description, estimated_token_overhead)
                VALUES
                    ('fp_flow_tracking', 0,
                     'Track FP directive consultations',
                     '~2% per directive check'),
                    ('ai_interaction_log', 0,
                     'Log user corrections and feedback',
                     '~3% per interaction'),
                    ('helper_function_logging', 0,
                     'Log directive execution performance',
                     '~5% per file write'),
                    ('issue_reports', 0,
                     'Log errors and roadblocks',
                     '~1% when errors occur'),
                    ('compliance_checking', 0,
                     'Track FP compliance patterns',
                     '~5% per compliance check');
                """
            )

            # Load and execute standard user settings (backup defaults, etc.)
            user_settings_sql_path = _get_initialization_path("standard_user_settings.sql")
            with open(user_settings_sql_path, 'r') as f:
                user_settings_sql = f.read()
            conn.executescript(user_settings_sql)

            conn.commit()

            prefs_tables = _get_table_names(conn)
        finally:
            conn.close()

        # Release notices announce upgrades; a project created by this release
        # has none to hear about. Later releases' notices still fire.
        seed_acknowledged_notices(prefs_db_path)

        # Step 6: Create .gitkeep files
        step = 6
        if not os.path.exists(gitkeep_path):
            with open(gitkeep_path, 'w') as f:
                pass

        # Step 6.5: Create .watchdogignore template at project root (user-editable,
        # gitignore-style patterns for files/dirs the watchdog should skip).
        if not os.path.exists(watchdogignore_path):
            with open(watchdogignore_path, 'w') as f:
                f.write(DEFAULT_WATCHDOGIGNORE_CONTENT)

        # Step 7: Verify created files exist
        step = 7
        for expected_path in (project_db_path, prefs_db_path, blueprint_dest, backups_dir):
            if not os.path.exists(expected_path):
                raise RuntimeError(f"Post-init check failed: expected file not found: {expected_path}")

        # Step 8: Cache project root for helper functions (only if not already set)
        try:
            get_cached_project_root()
            # Already set — don't overwrite (prevents session hijacking)
        except RuntimeError:
            set_project_root(project_root)

        # Step 9: Return success
        files_created, files_already_present = partition_init_artifacts(artifacts, pre_existing)

        # Auto-bundle init supportive context for discovery phase
        supportive_context_init = _get_supportive_context_safe('init')

        init_data = {
            'success': True,
            'project_root': project_root,
            'aimfp_dir': aimfp_dir,
            'files_created': files_created,
            'files_already_present': files_already_present,
            'tables_created': {
                'project_db': project_tables,
                'user_prefs_db': prefs_tables,
            },
            'infrastructure_entries': 8,
            'git_status': git_status,
            'next_phase': 'AI populates infrastructure and blueprint',
            'supportive_context_init': supportive_context_init,
        }
        return Result(
            success=True,
            data=init_data,
            return_statements=gate_return_statements(
                get_return_statements("aimfp_init"), init_data),
        )

    except Exception as e:
        # Cleanup: once past step 1, remove only what this init created
        cleanup_performed = step >= 2 and _effect_remove_created_init_paths(
            cleanup_targets_for_failed_init(
                aimfp_dir, (backups_dir, gitkeep_path, project_db_path, prefs_db_path, blueprint_dest),
                pre_existing,
            )
        )

        return Result(
            success=False,
            data={
                'success': False,
                'error': str(e),
                'failed_step': step,
                'cleanup_performed': cleanup_performed,
            },
            error=str(e),
        )


def partition_init_artifacts(
    artifacts: Tuple[Tuple[str, str], ...],
    pre_existing: frozenset,
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """
    Pure: Split init artifacts into those this init created and those already present.

    Args:
        artifacts: (report_label, absolute_path) pairs in report order
        pre_existing: Absolute paths that existed before init wrote anything

    Returns:
        (files_created, files_already_present) — tuples of report labels
    """
    created = tuple(label for label, path in artifacts if path not in pre_existing)
    present = tuple(label for label, path in artifacts if path in pre_existing)
    return created, present


def cleanup_targets_for_failed_init(
    aimfp_dir: str,
    inner_paths: Tuple[str, ...],
    pre_existing: frozenset,
) -> Tuple[str, ...]:
    """
    Pure: Decide what to delete after a failed init without touching prior files.

    When init created the project folder itself, the whole folder goes. When the
    folder already existed (e.g. a lost project.db beside surviving backups),
    only the inner paths init created are removed. aimfp_dir is the LEAF: for a
    project-dir override like '.svamanas/brain' only brain/ is removed, never
    the .svamanas/ it sits in.

    Args:
        aimfp_dir: Absolute path to the project folder (get_aimfp_project_dir)
        inner_paths: Absolute paths init may write inside aimfp_dir
        pre_existing: Absolute paths that existed before init wrote anything

    Returns:
        Absolute paths to remove (files or directories)
    """
    if aimfp_dir not in pre_existing:
        return (aimfp_dir,)
    return tuple(path for path in inner_paths if path not in pre_existing)


def _effect_snapshot_existing_paths(paths: Tuple[str, ...]) -> frozenset:
    """Effect: Return the subset of paths that currently exist on disk."""
    return frozenset(path for path in paths if os.path.exists(path))


def _effect_remove_path(path: str) -> bool:
    """Effect: Delete one file or directory tree; True if something was removed."""
    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
            return True
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError:
        pass
    return False


def _effect_remove_created_init_paths(paths: Tuple[str, ...]) -> bool:
    """Effect: Delete every given path (all attempted); True if anything was removed."""
    return any(tuple(_effect_remove_path(path) for path in paths))


def _get_template_path() -> str:
    """Pure: Get path to ProjectBlueprint template."""
    helpers_dir = Path(__file__).parent.parent  # src/aimfp/helpers/
    return str(helpers_dir.parent / "templates" / "ProjectBlueprint_template.md")


def _get_schema_path(schema_file: str) -> str:
    """Pure: Get path to a database schema file."""
    helpers_dir = Path(__file__).parent.parent  # src/aimfp/helpers/
    return str(helpers_dir.parent / "database" / "schemas" / schema_file)


def _get_initialization_path(init_file: str) -> str:
    """Pure: Get path to a database initialization file."""
    helpers_dir = Path(__file__).parent.parent  # src/aimfp/helpers/
    return str(helpers_dir.parent / "database" / "initialization" / init_file)


# ============================================================================
# aimfp_status
# ============================================================================

def aimfp_status(
    type: str = "quick",
) -> Result:
    """
    Status orchestrator. `type` picks the tier (see status_payload.py):

    - 'quick' (default): position only, sized for completion loops. Path,
      milestone and focused work with their flows/themes, item names, other
      open work in the milestone, structure gap count.
    - 'summary': the reload after lost or compacted context. quick plus
      purpose/goals, infrastructure, recent files annotated with
      flows/themes/module, recent notes, recent history, active branches,
      and the core supportive context.
    - 'detailed': summary plus the full work tree.

    Structure is attached to what the payload shows; the full theme/flow/module
    map is on demand (get_all_themes, get_all_flows, get_all_modules,
    get_structure_health).

    Args:
        type: 'quick' (default), 'summary', or 'detailed'

    Returns:
        Result with data={initialized, tier, project, position, structure, ...};
        keys with nothing to report are omitted.
        If not initialized: data={initialized: False}
    """
    if type not in VALID_STATUS_TYPES:
        return Result(
            success=False,
            error=f"Invalid type '{type}'. Valid: {sorted(VALID_STATUS_TYPES)}",
        )

    try:
        project_root = resolve_project_root()
    except RuntimeError:
        project_root = None

    if project_root is None or not os.path.isdir(get_aimfp_project_dir(project_root)):
        data = {'initialized': False}
        return Result(
            success=True,
            data=data,
            return_statements=gate_return_statements(
                get_return_statements("aimfp_status"), data),
        )

    try:
        tier = type
        full = tier != TIER_QUICK
        status_result = get_project_status("summary")
        status_data = status_result.data if status_result.success else {}
        hierarchy = status_data.get('hierarchy') or {}
        blocked = status_data.get('blocked_items') or ()

        project_metadata: Dict[str, Any] = {}
        infrastructure: Tuple[Dict[str, Any], ...] = ()
        recent_notes: Tuple[Dict[str, Any], ...] = ()
        git_state: Tuple[Dict[str, Any], ...] = ()
        parent_task: Optional[Dict[str, Any]] = None
        rows = None

        conn = _open_project_connection(project_root)
        try:
            row = conn.execute("SELECT * FROM project LIMIT 1").fetchone()
            project_metadata = row_to_dict(row) if row else {}
            infrastructure = rows_to_tuple(
                conn.execute("SELECT * FROM infrastructure ORDER BY id").fetchall())
            if full:
                # Last 10, metadata only, 7-day window, noise types excluded
                recent_notes = rows_to_tuple(conn.execute(
                    "SELECT id, note_type, reference_table, reference_id, "
                    "source, directive_name, severity, created_at "
                    "FROM notes "
                    "WHERE created_at >= datetime('now', '-7 days') "
                    "AND note_type NOT IN ('entry_deletion', 'completed', 'obsolete') "
                    "ORDER BY created_at DESC LIMIT 10"
                ).fetchall())
                git_state = rows_to_tuple(
                    conn.execute("SELECT * FROM work_branches ORDER BY id DESC").fetchall())
            parent_task = _query_focus_parent_task(conn, hierarchy.get('current_focus'))
            rows = query_structure_rows(conn)
        finally:
            conn.close()

        focus_ms, _flows = focus_scope(hierarchy.get('current_focus'), parent_task)
        ms_id = focus_ms if focus_ms is not None else (hierarchy.get('active_milestone') or {}).get('id')
        open_work_result = get_open_work(milestone_id=ms_id) if ms_id is not None else None
        open_work = open_work_result.data if open_work_result and open_work_result.success else {}

        position, work_focus = build_position(
            hierarchy, parent_task, open_work, rows, tier, blocked)
        structure = focus_structure_gaps(compute_structure_gaps(rows), work_focus)

        user_directives_status = project_metadata.get('user_directives_status')
        user_directives_data = _active_user_directive_count(project_root, user_directives_status)
        case_2_routing = None
        if user_directives_status is not None:
            case_2_routing = {
                'is_case_2': True,
                'status': user_directives_status,
                'phase': _get_case_2_phase(user_directives_status),
                'next_action': _get_case_2_next_action(user_directives_status),
            }

        stored_root = next(
            (r.get('value') for r in infrastructure if r.get('type') == 'project_root'),
            None,
        )

        data = drop_empty({
            'initialized': True,
            'tier': tier,
            'project': compact_project_metadata(project_metadata, tier),
            # Read-only report: aimfp_run rewrites the record, status never does
            'stored_root_mismatch': stored_root_mismatch(stored_root, project_root),
            'position': position,
            # Nothing to work in yet: discovery creates paths and milestones
            'discovery_pending': True if not rows.milestones else None,
            'structure': structure if structure.get('total_gaps') else None,
            'user_directives_status': user_directives_status,
            'user_directives_data': user_directives_data,
            'case_2_routing': case_2_routing,
        })
        if full:
            data = drop_empty({
                **data,
                'infrastructure': compact_infrastructure(infrastructure),
                'recent_files': annotate_recent_files(hierarchy.get('recent_files') or (), rows),
                'history': compact_history(hierarchy.get('historical') or {}),
                'recent_notes': recent_notes,
                'branches': active_branches(git_state),
                'supportive_context': _get_supportive_context_safe(),
            })
        if tier == TIER_DETAILED:
            detailed = get_project_status("detailed")
            data = {**data, 'tree': (detailed.data or {}).get('tree') if detailed.success else None}

        return Result(
            success=True,
            data=data,
            return_statements=gate_return_statements(
                get_return_statements("aimfp_status"), data),
        )

    except Exception as e:
        return Result(success=False, error=f"Status failed: {str(e)}")


def _query_focus_parent_task(
    conn: Any,
    focus: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Effect: The parent task of a subtask focus, or the paused task of a sidequest focus."""
    if not focus:
        return None
    task_id = {
        'subtask': focus.get('parent_task_id'),
        'sidequest': focus.get('paused_task_id'),
    }.get(focus.get('item_type'))
    if task_id is None:
        return None
    row = conn.execute(
        "SELECT id, milestone_id, flow_ids FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return row_to_dict(row) if row else None


def _active_user_directive_count(
    project_root: str,
    user_directives_status: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Effect: Active user-directive count for Case 2 projects in progress/active, else None."""
    if user_directives_status not in ('in_progress', 'active'):
        return None
    directives_db_path = get_user_directives_db_path(project_root)
    if not database_exists(directives_db_path):
        return None
    try:
        conn = _open_directives_connection(project_root)
        try:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM user_directives WHERE is_active = 1"
            ).fetchone()
            return {'active_count': row['cnt'] if row else 0}
        finally:
            conn.close()
    except Exception:
        return {'error': 'Could not access user_directives.db'}


# ============================================================================
# Session watchdog switch (python -m aimfp --no-watchdog)
# ============================================================================
#
# A host that runs its own watcher on this server's root (svamanas watches its
# home in-process) starts the server with --no-watchdog. aimfp_run then never
# spawns the daemon, but still reconciles and reports the reminders that the
# host's watcher writes into the same <project folder>/watchdog/.

_session_watchdog_enabled: bool = True

WATCHDOG_DISABLED_BY = '--no-watchdog'
WATCHDOG_DISABLED_NOTICE = (
    "Watchdog daemon disabled by --no-watchdog: the host that started this "
    "server runs its own watcher on this project. Its reminders are reported "
    "here. No action needed; do not try to restart it."
)


def set_session_watchdog_enabled(enabled: bool) -> None:
    """Effect: Allow or forbid aimfp_run to spawn the watchdog daemon (process-wide)."""
    global _session_watchdog_enabled
    _session_watchdog_enabled = bool(enabled)


def session_watchdog_enabled() -> bool:
    """Effect: Whether aimfp_run may spawn the watchdog daemon in this process."""
    return _session_watchdog_enabled


def disabled_watchdog_status(watchdog_read: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pure: Watchdog data for a server started with --no-watchdog.

    Reports status 'disabled' (not 'failed' or 'not_running', which would tell
    the AI to restart it) while passing the reminders through unchanged.
    """
    return {
        'started': False,
        'confirmed': False,
        'start_error': None,
        'status': 'disabled',
        'disabled_by': WATCHDOG_DISABLED_BY,
        'reminders': watchdog_read.get('reminders', ()),
        'notice': WATCHDOG_DISABLED_NOTICE,
    }


# ============================================================================
# aimfp_run
# ============================================================================

def aimfp_run(is_new_session: bool = False, start_watchdog: Optional[bool] = None) -> Result:
    """
    Main entry point orchestrator. Called on every AI interaction.

    When is_new_session=True, bundles comprehensive startup data including
    status (with infrastructure, supportive context, modules summary),
    user settings, guidance, watchdog, and deferred notes.

    FP directive index and all directive names are NOT bundled — available
    on demand via get_fp_directive_index() and search_directives().
    Modules summary is included within status (not duplicated at top level).

    When is_new_session=False, returns lightweight watchdog reminders only.

    Args:
        is_new_session: True for first interaction / new session / after breaks
        start_watchdog: Spawn the detached watchdog subprocess on a new
            session. None (default) follows the process switch: spawn,
            unless the server was started with --no-watchdog, in which case
            status reports 'disabled'. Embedding hosts pass False to run the
            watcher in-process instead (see aimfp.watchdog.start_watcher);
            reconciliation and reminder reading still run, watchdog status
            reports 'external'. An explicit True always spawns.

    Returns:
        If is_new_session=True:
            Result with data={
                status: dict (from aimfp_status, includes infrastructure,
                    supportive_context, modules_summary, recent_notes),
                user_settings: dict,
                guidance: dict,
                watchdog: dict,
                case_2_context: dict or None,
                backup: dict,
                migration: dict,
                deferred_notes: tuple
            }

        If is_new_session=False:
            Result with data={
                guidance: dict,
                common_starting_points: tuple (includes get_supportive_context() reference)
            }
    """
    try:
        if not is_new_session:
            # Checkpoint call — only returns data when watchdog has reminders
            try:
                project_root = get_cached_project_root()
            except RuntimeError:
                return Result(
                    success=True,
                    data={},
                    return_statements=_run_return_statements({}, get_return_statements("aimfp_run")),
                )

            _refresh_structure_reminders_safe(project_root)
            _refresh_audit_drift_reminders_safe(project_root)
            watchdog_data = _read_reminders(project_root)
            if not _session_watchdog_enabled:
                watchdog_data = disabled_watchdog_status(watchdog_data)
            # Edits to tracked files never pass through a tracking call: link them
            # to the work in progress here, so get_task_context and the
            # completion audit see them
            _link_changed_files_safe(project_root, watchdog_data.get('reminders', ()))

            watchdog_view = actionable_watchdog_view(watchdog_data)
            data = {'watchdog': watchdog_view} if watchdog_view['reminders'] else {}
            return Result(
                success=True,
                data=data,
                return_statements=_run_return_statements(data, get_return_statements("aimfp_run")),
            )

        # Full session bundle — need project_root from core or environment
        # aimfp_run discovers project_root by scanning for .aimfp-project/
        project_root = _discover_project_root()

        if project_root is None:
            data = {
                'initialized': False,
                'supportive_context': _get_supportive_context_safe(),
                'message': 'No AIMFP project found. Run aimfp_init to initialize.',
            }
            return Result(
                success=True,
                data=data,
                return_statements=_run_return_statements(data, get_return_statements("aimfp_run")),
            )

        # Cache project root for helper functions
        set_project_root(project_root)

        # Worktree self-heal: when running inside a linked git worktree, the
        # committed project.db still carries the MAIN checkout's paths in
        # infrastructure. Reconcile source_directory FIRST (it uses the still-
        # stored, possibly main-anchored project_root to relativize correctly),
        # then project_root, so get_project_root()/get_source_directory()/
        # aimfp_status and the watchdog all track the worktree and the worktree's
        # project.db is self-consistent. No-op for normal single-tree projects.
        source_directory_rewritten = reconcile_stored_source_directory(project_root)
        project_root_rewritten = _reconcile_stored_project_root(project_root)

        # Watchdog: start subprocess first (skip reconciliation — we run it here),
        # then run reconciliation synchronously to eliminate race condition,
        # then read reminders (now includes reconciliation results).
        if start_watchdog is None and not _session_watchdog_enabled:
            # Started with --no-watchdog: the host's watcher writes reminders
            _run_reconciliation_sync(project_root)
            watchdog_data = disabled_watchdog_status(_read_reminders(project_root))
        elif start_watchdog is None or start_watchdog:
            watchdog_start = _start_watchdog(project_root)
            _run_reconciliation_sync(project_root)
            watchdog_read = _read_reminders(project_root)
            watchdog_data = _reconcile_watchdog_status(watchdog_start, watchdog_read)
        else:
            # Embedding host owns the watcher (aimfp.watchdog.start_watcher)
            _run_reconciliation_sync(project_root)
            watchdog_read = _read_reminders(project_root)
            watchdog_data = {**watchdog_read, 'status': 'external'}

        # Bundle: status at the reload tier (includes the core supportive context)
        status_result = aimfp_status(type="summary")
        status_data = status_result.data if status_result.success else {}

        user_settings = compact_user_settings(_get_user_settings_safe(project_root))

        # Bundle: Case 2 context (if this is a Case 2 project)
        user_directives_status = status_data.get('user_directives_status')
        case_2_context = _build_case_2_context(
            status_data, _get_directive_health_safe())

        # Coding context once there is work to code (a milestone exists);
        # before that the next step is discovery, which the core context covers.
        has_milestone = bool((status_data.get('position') or {}).get('milestone'))
        supportive_context_coding = (
            _get_supportive_context_safe('coding') if has_milestone else None)
        supportive_context_case2 = (
            _get_supportive_context_safe('case2') if user_directives_status is not None else None)

        # Inactivity backup: reported only when one was actually taken
        backup_data = check_and_run_backup()

        # Scheduled backup: reported (never run) when due, so the AI asks the user
        scheduled_backup = _check_scheduled_backup_safe()

        # One-time release notices: None in the steady state
        pending_notices = _get_pending_notices_safe()

        migration_data = compact_migration(
            _check_pending_migrations(project_root, get_project_dir_name(project_root)))

        deferred_notes = _get_deferred_notes_summary(project_root)

        data = drop_empty({
            'project_root': project_root,
            # Present only when this call rewrote a stale record
            'project_root_rewritten': project_root_rewritten,
            'source_directory_rewritten': source_directory_rewritten,
            'status': status_data,
            'user_settings': user_settings,
            'supportive_context_coding': supportive_context_coding,
            'supportive_context_case2': supportive_context_case2,
            'watchdog': actionable_watchdog_view(watchdog_data),
            'case_2_context': case_2_context,
            'backup': backup_data if (backup_data or {}).get('triggered') else None,
            'scheduled_backup': scheduled_backup if (scheduled_backup or {}).get('due') else None,
            'notices': pending_notices,
            'migration': migration_data,
            'deferred_notes': deferred_notes,
        })

        return Result(
            success=True,
            data=data,
            return_statements=_run_return_statements(data, get_return_statements("aimfp_run")),
        )

    except Exception as e:
        return Result(success=False, error=f"aimfp_run failed: {str(e)}")


# Bundled sections whose guidance belongs to another tool: (path in the
# aimfp_run payload, owning helper). The owner's statements ship only when the
# section is present, gated against the section's own data.
RUN_SECTION_OWNERS: Tuple[Tuple[str, str], ...] = (
    ('status', 'aimfp_status'),
    ('notices', 'get_pending_notices'),
    ('scheduled_backup', 'check_scheduled_backup_due'),
    ('case_2_context.health', 'check_directive_health'),
)


def _run_return_statements(data: Dict[str, Any], own_statements: Tuple[str, ...]) -> Tuple[str, ...]:
    """
    Effect: aimfp_run's statements for this payload: its own statements gated on
    the payload, then the owning tool's statements for each bundled section
    present. Loads the owners' statements from the core database.
    """
    own = gate_return_statements(own_statements, data)
    owners = tuple(
        (path, helper, get_return_statements(helper))
        for path, helper in RUN_SECTION_OWNERS
    )
    return tuple(dict.fromkeys(own + section_return_statements(data, owners)))


def _check_scheduled_backup_safe() -> Optional[Dict[str, Any]]:
    """
    Effect: Run the scheduled-backup check, degrading to None on any failure.

    Session start must never fail because of a backup check, so every error is
    swallowed — a missing backup notice is a far smaller problem than a session
    that will not open.

    Returns:
        The check payload, or None when disabled or unavailable
    """
    try:
        from .backup import check_scheduled_backup_due
        result = check_scheduled_backup_due()
        if not result.success or not result.data:
            return None
        return result.data if result.data.get('scheduled') else None
    except Exception:
        return None


def _get_directive_health_safe(
    project_root: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Effect: Assess user directive health, degrading to None on any failure.

    Session start must never fail because of a monitoring read, so every error
    is swallowed - the same reasoning as _check_scheduled_backup_safe.

    Returns None when there is nothing worth saying: a Use Case 1 project, no
    directives, or everything healthy. Only directives NEEDING ATTENTION are
    carried, alongside the counts, because the runner fires with no AI session
    open and nobody has seen these outcomes.

    Returns:
        {'summary': {state: count}, 'needs_attention': True,
         'directives': [{name, health, detail}, ...]}, or None
    """
    try:
        from ..user_directives.monitoring import check_directive_health
        result = check_directive_health(project_root=project_root)
        if not result.success or not result.needs_attention:
            return None
        return {
            'summary': result.summary,
            'needs_attention': True,
            'directives': [
                {
                    'directive_id': d.directive_id,
                    'name': d.name,
                    'health': d.health,
                    'detail': d.detail,
                }
                for d in result.directives if d.health != 'ok'
            ],
        }
    except Exception:
        return None


def _get_pending_notices_safe() -> Optional[List[Dict[str, Any]]]:
    """
    Effect: Fetch unacknowledged release notices, degrading to None on any failure.

    Returns None rather than an empty list when nothing is pending, so the payload
    carries no key at all in the steady state — an always-present empty field is
    noise the AI has to read past on every single session.

    Returns:
        List of pending notices, or None when there are none or the lookup failed
    """
    try:
        from .notices import get_pending_notices
        result = get_pending_notices()
        if not result.success or not result.notices:
            return None
        return list(result.notices)
    except Exception:
        return None


def _build_case_2_context(
    status_data: Dict[str, Any],
    health: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Pure: Build the Case 2 context dict from status data, or None for
    Case 1 projects. Shared by aimfp_run and build_status_bundle.

    `health` is read separately by _get_directive_health_safe and passed in,
    so this stays pure. It is omitted from the payload entirely when there is
    nothing to report - a section that appears every session saying everything
    is fine trains the reader to skip it, and then it is not read on the
    session that matters.
    """
    user_directives_status = status_data.get('user_directives_status')
    if user_directives_status is None:
        return None
    context = {
        'is_case_2': True,
        'status': user_directives_status,
        'phase': _get_case_2_phase(user_directives_status),
        'next_action': _get_case_2_next_action(user_directives_status),
        'pipeline': 'parse → validate → implement → approve → activate',
        'note': 'Implementation phase uses standard Case 1 development (file tracking, tasks, milestones)',
        'user_directive_names': (
            'user_directive_parse', 'user_directive_validate',
            'user_directive_implement', 'user_directive_approve',
            'user_directive_activate', 'user_directive_monitor',
            'user_directive_update', 'user_directive_deactivate',
            'user_directive_status'
        ),
        'routing': status_data.get('case_2_routing'),
    }
    if health:
        context['health'] = health
    return context


def build_status_bundle(project_root: Optional[str] = None) -> Result:
    """
    Effect: Assemble the aimfp_run session bundle minus side effects.

    Public embedding API — the data core of aimfp_run(is_new_session=True):
    status (aimfp_status summary), user settings, Case 2 context, and
    deferred notes. Deliberately does NOT: spawn or touch the watchdog, run
    backups or reconciliation, check migrations (check_pending_migrations),
    or include the MCP-oriented guidance / supportive-context strings
    (get_supportive_context covers those on demand).

    The status stack resolves the project root through the session cache.
    When project_root is passed and the cache is unbound, the cache is bound
    to it (same effect as aimfp_run). A project_root that CONFLICTS with an
    already-bound cache is refused rather than silently served from the
    wrong project — for cross-project reads use the per-helper project_root
    parameters instead.

    Args:
        project_root: Explicit root for embedding hosts; defaults to the
            cached/discovered session root

    Returns:
        Result with data={
            project_root, status, user_settings, case_2_context,
            deferred_notes
        }
    """
    try:
        if project_root is None:
            root = resolve_project_root()
        else:
            root = project_root
            try:
                cached = get_cached_project_root()
            except RuntimeError:
                set_project_root(root)
                cached = root
            if os.path.realpath(cached) != os.path.realpath(root):
                return Result(
                    success=False,
                    error=(
                        f"Process is bound to project root '{cached}'; cannot "
                        f"build a status bundle for '{root}'. The status stack "
                        "resolves through the session cache — use per-helper "
                        "project_root parameters for cross-project reads."
                    ),
                )
    except RuntimeError as e:
        return Result(success=False, error=str(e))

    try:
        # Reload tier minus the core supportive context: embedding hosts load
        # reference text on demand (get_supportive_context).
        status_result = aimfp_status(type="summary")
        status_data = {
            k: v for k, v in (status_result.data if status_result.success else {}).items()
            if k != 'supportive_context'
        }

        return Result(
            success=True,
            data={
                'project_root': root,
                'status': status_data,
                'user_settings': _get_user_settings_safe(root),
                'case_2_context': _build_case_2_context(
                    status_data, _get_directive_health_safe(project_root)),
                'deferred_notes': _get_deferred_notes_summary(root),
            },
        )
    except Exception as e:
        return Result(success=False, error=f"build_status_bundle failed: {str(e)}")


def _reconcile_watchdog_status(
    watchdog_start: Dict[str, Any],
    watchdog_read: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Pure: Merge the watchdog start result and reminder-read result into one
    coherent status the AI can act on.

    `_start_watchdog` knows whether the subprocess launched; `_read_reminders`
    only knows whether the PID file exists yet. Right after a fresh start the
    PID file usually is not there, so `_read_reminders` reports 'not_running'
    with a "restart it" notice. Emitting that next to started:true is
    self-contradictory and makes the AI either alarm the user or loop calling
    aimfp_run to "restart" the watchdog on every new session.

    Collapses to exactly one coherent state:
        - 'ok'       : running and healthy
        - 'starting' : just launched, PID not yet registered (no restart!)
        - 'failed'   : launch failed / subprocess exited (real error surfaced)
        - otherwise  : pass the read status/notice through unchanged

    Returns the watchdog_data dict for the session bundle.
    """
    started_ok = (
        watchdog_start.get('started') is True
        and not watchdog_start.get('error')
    )
    raw_status = watchdog_read.get('status', 'unknown')

    if not started_ok:
        wd_status = 'failed'
        wd_notice = (
            watchdog_start.get('error')
            or "Watchdog did not start; file change monitoring is inactive."
        )
    elif raw_status == 'ok':
        wd_status = 'ok'
        wd_notice = None
    elif raw_status in ('not_running', 'no_reminders_file'):
        # Just launched this call but the subprocess has not registered its
        # PID yet. It is initializing, not down. Do NOT tell the AI to
        # restart it (that causes restart loops on a fresh session).
        wd_status = 'starting'
        wd_notice = (
            "Watchdog was just started and is still initializing (PID not "
            "yet registered). This is expected at the start of a new "
            "session — file monitoring will be active momentarily. No "
            "action needed; do not restart it."
        )
    else:
        wd_status = raw_status
        wd_notice = watchdog_read.get('notice')

    return {
        'started': watchdog_start.get('started', False),
        'confirmed': watchdog_start.get('confirmed', False),
        'start_error': watchdog_start.get('error'),
        'status': wd_status,
        'reminders': watchdog_read.get('reminders', ()),
        'notice': wd_notice,
    }


def _start_watchdog(project_root: str) -> Dict[str, Any]:
    """
    Effect: Start watchdog subprocess for the project.

    Kills any existing watchdog process, then starts a new watchdog
    subprocess. Does NOT clear reminders — that is handled by
    _read_and_clear_reminders after reading, ensuring persistence.

    Returns:
        dict with {started: bool, confirmed: bool, error: str or None}
        - started:   the subprocess was launched (Popen succeeded)
        - confirmed: the subprocess wrote its PID file (genuinely running)
                     within the wait window
        - error:     populated only on a real failure (launch failed, or the
                     subprocess exited during initialization)
    """
    import signal
    import subprocess
    import sys
    import time

    from ...watchdog.config import get_watchdog_dir, get_pid_path
    from ...database.connection import project_dir_cli_args

    watchdog_dir = get_watchdog_dir(project_root)
    pid_path = get_pid_path(project_root)

    # Kill existing watchdog if running
    if os.path.isfile(pid_path):
        try:
            with open(pid_path, 'r') as f:
                old_pid = int(f.read().strip())
            os.kill(old_pid, signal.SIGTERM)
        except (ValueError, OSError, ProcessLookupError):
            pass
        try:
            os.remove(pid_path)
        except OSError:
            pass

    # Start new watchdog subprocess (inherits parent lifecycle)
    # Note: reminders are NOT cleared here — _read_and_clear_reminders handles that
    # after reading, so previous-session findings persist until consumed.
    try:
        os.makedirs(watchdog_dir, exist_ok=True)
        proc = subprocess.Popen(
            [sys.executable, '-m', 'aimfp.watchdog', project_root, '--skip-reconciliation',
             *project_dir_cli_args(project_root)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return {
            'started': False,
            'confirmed': False,
            'error': f"Watchdog failed to start: {str(e)}. "
                     "Verify the watchdog module is installed (aimfp.watchdog package).",
        }

    # Popen returns immediately, but the subprocess still has to boot the
    # interpreter, import its modules, and read project.db/user_preferences.db
    # before it writes its PID file. Callers that check the PID right away
    # would see a false 'not_running'. Wait (bounded) for the PID to appear,
    # and also catch an early exit (e.g. source_directory not configured) so
    # we report a real failure instead of a contradictory
    # "started but not running".
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if os.path.isfile(pid_path):
            return {'started': True, 'confirmed': True, 'error': None}
        exit_code = proc.poll()
        if exit_code is not None:
            return {
                'started': False,
                'confirmed': False,
                'error': (
                    f"Watchdog subprocess exited during initialization "
                    f"(exit code {exit_code}) before it began monitoring. "
                    "Common causes: source_directory not set in the project's "
                    "infrastructure table, or the aimfp.watchdog module is not "
                    "installed."
                ),
            }
        time.sleep(0.05)

    # Still alive but slow to register its PID (heavily loaded machine). It is
    # starting, not failed — callers must not instruct the AI to restart it.
    return {'started': True, 'confirmed': False, 'error': None}


def _run_reconciliation_sync(project_root: str) -> None:
    """
    Effect: Run watchdog reconciliation synchronously.

    Called from aimfp_run before reading reminders so that startup
    reconciliation results are immediately available — eliminates
    the race condition where the async subprocess writes reminders
    after aimfp_run has already read the file.

    Creates the watchdog folder first: reminders are appended into it, and
    only the daemon launch used to create it, so with no daemon (an embedding
    host's start_watchdog=False, or --no-watchdog) the findings were dropped.
    """
    try:
        from ...watchdog.config import get_watchdog_dir
        from ...watchdog.reconciliation import run_startup_reconciliation
        os.makedirs(get_watchdog_dir(project_root), exist_ok=True)
        run_startup_reconciliation(project_root)
    except Exception:
        pass  # Non-critical — subprocess fallback will catch issues


def _refresh_structure_reminders_safe(project_root: str) -> None:
    """
    Effect: Recompute the watchdog's structure_* reminders at a checkpoint, so a
    file tracked mid-session without a flow or module is reported now rather
    than at the next session start. Never raises.
    """
    try:
        from ...watchdog.reconciliation import refresh_structure_reminders
        refresh_structure_reminders(project_root)
    except Exception:
        pass


def _refresh_audit_drift_reminders_safe(project_root: str) -> None:
    """
    Effect: Re-audit the files holding audit_drift reminders at a checkpoint,
    so drift fixed through the database since the edit is no longer reported.
    Never raises.
    """
    try:
        from ...watchdog.reconciliation import refresh_audit_drift_reminders
        refresh_audit_drift_reminders(project_root)
    except Exception:
        pass


def _read_reminders(project_root: str) -> Dict[str, Any]:
    """
    Effect: Read watchdog reminders WITHOUT clearing them.

    Reminders persist until explicitly cleared via clear_watchdog().
    This ensures findings survive across sessions even if the AI
    doesn't process them immediately.

    Always reads reminders.json if it exists, regardless of PID file
    status. The PID check only affects the status field — reconciliation
    may have written results before the subprocess creates its PID file.

    Returns:
        dict with {
            status: 'ok' | 'not_running' | 'no_reminders_file',
            reminders: tuple of reminder dicts,
            notice: str or None
        }
    """
    from ...watchdog.config import get_reminders_path, get_pid_path, get_watchdog_dir
    from ...watchdog.reminders import _effect_read_reminders

    pid_path = get_pid_path(project_root)
    reminders_path = get_reminders_path(project_root)

    is_running = os.path.isfile(pid_path)

    # Always read reminders if the file exists — reconciliation writes
    # results synchronously before the subprocess creates its PID file,
    # so gating on PID would drop those results.
    if not os.path.isfile(reminders_path):
        status = 'not_running' if not is_running else 'no_reminders_file'
        notice = (
            "Watchdog process is not running. File change monitoring is inactive. "
            "Call aimfp_run(is_new_session=true) to restart, or verify the "
            "watchdog module is installed."
        ) if not is_running else (
            "Watchdog PID file exists but reminders file is missing. "
            "Watchdog may have failed to initialize. Check "
            f"{get_watchdog_dir(project_root)}."
        )
        return {
            'status': status,
            'reminders': (),
            'notice': notice,
        }

    reminders = _effect_read_reminders(reminders_path)

    if not is_running:
        return {
            'status': 'not_running',
            'reminders': reminders,
            'notice': "Watchdog process is not running. File change monitoring is inactive. "
                      "Call aimfp_run(is_new_session=true) to restart, or verify the "
                      "watchdog module is installed.",
        }

    return {
        'status': 'ok',
        'reminders': reminders,
        'notice': None,
    }



def _get_case_2_phase(status: str) -> str:
    """Pure: Get human-readable phase name for Case 2 status."""
    phases = {
        'pending_discovery': 'Discovery (Case 2 selected, defining project shape)',
        'pending_parse': 'Onboarding (waiting for directive files)',
        'in_progress': 'Implementation (building automation code)',
        'active': 'Execution (directives running)',
        'disabled': 'Paused (directives stopped)',
    }
    return phases.get(status, f'Unknown ({status})')


def _get_case_2_next_action(status: str) -> str:
    """Pure: Get recommended next action for Case 2 status."""
    actions = {
        'pending_discovery': 'Complete project discovery with automation context',
        'pending_parse': 'Discuss directive files with user - where are they or help create them',
        'in_progress': 'Continue building automation code or complete pending tasks',
        'active': 'Monitor execution, check health, handle any updates',
        'disabled': 'Offer to reactivate directives or discuss modifications',
    }
    return actions.get(status, 'Check status and determine next step')


def _get_user_settings_safe(project_root: str) -> Tuple[Dict[str, Any], ...]:
    """Effect: Get user settings rows, returning () on failure."""
    try:
        from ..user_preferences.management import get_user_settings
        result = get_user_settings()
        if result.success:
            return result.settings if hasattr(result, 'settings') and result.settings else ()
        return ()
    except Exception:
        return ()


def _get_fp_directive_index_safe() -> Dict[str, Any]:
    """Effect: Get FP directive index, returning empty dict on failure."""
    try:
        from ..core.directives_1 import get_fp_directive_index
        result = get_fp_directive_index()
        if result.success:
            return result.index if hasattr(result, 'index') and result.index else {}
        return {}
    except Exception:
        return {}


def _get_all_directive_names_safe() -> Tuple[str, ...]:
    """Effect: Get all directive names, returning empty tuple on failure."""
    try:
        from ..core.directives_1 import get_all_directive_names
        result = get_all_directive_names()
        if result.success:
            return result.names if hasattr(result, 'names') and result.names else ()
        return ()
    except Exception:
        return ()


def _get_supportive_context_safe(variant: str = 'core') -> str:
    """Effect: Get supportive context content, returning empty string on failure."""
    try:
        from ..shared.supportive_context import get_supportive_context
        result = get_supportive_context(variant=variant)
        if result.success and result.data:
            return result.data.get('content', '')
        return ''
    except Exception:
        return ''


def _get_deferred_notes_summary(project_root: str) -> Tuple[Dict[str, Any], ...]:
    """Effect: Get metadata for all deferred notes (excludes content for token savings)."""
    try:
        conn = _open_project_connection(project_root)
        try:
            cursor = conn.execute(
                "SELECT id, note_type, reference_table, reference_id, source, severity, "
                "directive_name, send_with_directive, created_at, updated_at "
                "FROM notes WHERE note_type = 'deferred' "
                "ORDER BY created_at DESC"
            )
            rows = cursor.fetchall()
            result = []
            for row in rows:
                d = {}
                for key in row.keys():
                    val = row[key]
                    if val is not None and val != '' and val != 0:
                        d[key] = val
                result.append(d)
            return tuple(result)
        finally:
            conn.close()
    except Exception:
        return ()


def _get_infrastructure_safe(project_root: str) -> Tuple[Dict[str, Any], ...]:
    """Effect: Get infrastructure data, returning empty tuple on failure."""
    try:
        from ..project.metadata import get_all_infrastructure
        result = get_all_infrastructure(project_root=project_root)
        if result.success:
            return result.infrastructure if hasattr(result, 'infrastructure') and result.infrastructure else ()
        return ()
    except Exception:
        return ()


# ============================================================================
# aimfp_end
# ============================================================================

def aimfp_end() -> Result:
    """
    Session termination orchestrator.

    Stops watchdog (if running) and delegates to get_project_status for
    project state. AI uses status data + conversation context to perform
    session audit, compliance checks, and summary generation.

    Returns:
        Result with data={
            success: bool,
            watchdog: {stopped: bool|None, final_reminders: list},
            project_state: dict (from get_project_status),
            structure_health: dict,
            audit: tracking audit of uncommitted work {scope, files_audited,
                counts, blocking, warnings, report_path}
        }
    """
    try:
        project_root = resolve_project_root()
    except RuntimeError:
        return Result(
            success=False,
            data={'initialized': False},
            error="Project root not established. Call aimfp_init or aimfp_run first.",
        )

    aimfp_dir = get_aimfp_project_dir(project_root)
    if not os.path.isdir(aimfp_dir):
        return Result(
            success=False,
            data={'initialized': False},
            error="No .aimfp-project/ directory found",
        )

    # Step 1: Watchdog — stop process and read reminders
    watchdog_data = _stop_watchdog(aimfp_dir)

    # Step 2: Project state via existing status helper
    status_result = get_project_status("summary")
    project_state = status_result.data if status_result.success else {}

    # Step 3: Modularity gaps left by this session's work
    structure_health = _structure_health_safe(project_root)

    # Step 4: Tracking audit of this session's work (uncommitted changes)
    from ..audit.tracking_audit import session_audit
    audit = session_audit(project_root)

    data = {
        'success': True,
        'watchdog': watchdog_data,
        'project_state': project_state,
        'structure_health': structure_health,
        'audit': audit,
    }
    return Result(
        success=True,
        data=data,
        return_statements=gate_return_statements(get_return_statements("aimfp_end"), data),
    )


# Watchdog reminder types that mean "this tracked file's content changed".
CHANGED_FILE_REMINDERS = frozenset({
    'timestamp_synced', 'audit_drift', 'missing_function', 'missing_db_function',
})


def changed_tracked_paths(reminders: Tuple[Dict[str, Any], ...]) -> Tuple[str, ...]:
    """Pure: Paths of files whose content changed, from watchdog reminders."""
    return tuple(dict.fromkeys(
        r['file'] for r in reminders
        if r.get('type') in CHANGED_FILE_REMINDERS and r.get('file')
    ))


def _link_changed_files_safe(project_root: str, reminders: Tuple[Dict[str, Any], ...]) -> None:
    """Effect: Link changed tracked files to the current in-progress work item (best effort)."""
    paths = changed_tracked_paths(tuple(reminders))
    if not paths:
        return
    try:
        from ..project.task_files import link_files_to_current_focus_effect
        conn = _open_project_connection(project_root)
        try:
            marks = ', '.join('?' * len(paths))
            ids = tuple(row[0] for row in conn.execute(
                f"SELECT id FROM files WHERE path IN ({marks})", paths).fetchall())
            link_files_to_current_focus_effect(conn, ids)
        finally:
            conn.close()
    except Exception:
        pass


def _structure_health_safe(project_root: str) -> Dict[str, Any]:
    """Effect: Structure gaps for the project, or {} when they cannot be read."""
    try:
        conn = _open_project_connection(project_root)
        try:
            return collect_structure_health(conn)[1]
        finally:
            conn.close()
    except Exception:
        return {}


def _stop_watchdog(aimfp_dir: str) -> Dict[str, Any]:
    """
    Effect: Stop watchdog process if running, read final reminders.

    Checks for PID file at .aimfp-project/watchdog/watchdog.pid.
    If found and process alive, kills it and reads reminders.json.
    If not found, returns stopped=None (watchdog not running).

    Args:
        aimfp_dir: Path to .aimfp-project/ directory

    Returns:
        dict with {stopped: bool|None, final_reminders: tuple}
    """
    import signal

    from ...watchdog.reminders import _effect_read_reminders, _effect_clear_reminders

    watchdog_dir = os.path.join(aimfp_dir, "watchdog")
    pid_file = os.path.join(watchdog_dir, "watchdog.pid")
    reminders_file = os.path.join(watchdog_dir, "reminders.json")

    if not os.path.isfile(pid_file):
        return {'stopped': None, 'final_reminders': ()}

    # Read reminders before killing process
    final_reminders = _effect_read_reminders(reminders_file)

    # Attempt to stop the watchdog process
    stopped = False
    try:
        with open(pid_file, 'r') as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
        stopped = True
    except (ValueError, OSError, ProcessLookupError):
        stopped = True

    # Clean up PID file and reminders
    try:
        os.remove(pid_file)
    except OSError:
        pass
    _effect_clear_reminders(reminders_file)

    return {'stopped': stopped, 'final_reminders': final_reminders}


def clear_watchdog() -> Result:
    """
    Clear watchdog reminders after they have been reviewed and handled.

    Reminders persist in .aimfp-project/watchdog/reminders.json until
    this function is called. Call after reviewing and addressing all
    watchdog findings (file deletions, unregistered files, etc.).

    Returns:
        Result with data={cleared: bool, count: int}
    """
    from ...watchdog.config import get_reminders_path
    from ...watchdog.reminders import _effect_read_reminders, _effect_clear_reminders

    try:
        project_root = get_cached_project_root()
    except RuntimeError:
        return Result(
            success=False,
            data={'cleared': False, 'count': 0},
            error="Project root not established. Call aimfp_run first.",
        )

    reminders_path = get_reminders_path(project_root)

    if not os.path.isfile(reminders_path):
        return Result(
            success=True,
            data={'cleared': True, 'count': 0},
        )

    existing = _effect_read_reminders(reminders_path)
    count = len(existing)
    _effect_clear_reminders(reminders_path)

    return Result(
        success=True,
        data={'cleared': True, 'count': count},
        return_statements=get_return_statements("clear_watchdog"),
    )
