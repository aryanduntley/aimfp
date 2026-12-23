"""
AIMFP Watchdog - Tracking Drift of Edited Files

What an edit left behind in the tracking: calls, functions, types, parameters
and type links that no longer match the code, and descriptions written for code
that has since changed. One audit_drift reminder per file, replaced on every
re-check and dropped once the file matches.

Reminders are read at checkpoints. Between checkpoints, _effect_drift_notice
gives the server one line for the next tool result, once per file, and only for
drift that has outlived SETTLE_SECONDS and a fresh look: right after an edit the
tracking is always behind, because it is just about to be recorded.

A file that cannot be read in full right now (half-edited, a language without
a reader) is not judged: its reminder stays as it is.
"""

import calendar
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Final, FrozenSet, Iterable, Mapping, Optional, Tuple

from .config import REMINDER_AUDIT_DRIFT, SEVERITY_WARNING, detect_language, get_reminders_path
from .reminders import _effect_read_reminders, _effect_replace_file_reminders, create_reminder, reminder_files


# Warnings an edit causes; the others need a person's judgement or an audit's context.
DRIFT_WARNINGS: Final[FrozenSet[str]] = frozenset({'missing_type_links', 'empty_type_definitions'})
SETTLE_SECONDS: Final[int] = 120
_NAMES_SHOWN: Final[int] = 5
_FILES_SHOWN: Final[int] = 5


# ============================================================================
# Immutable Records
# ============================================================================

@dataclass(frozen=True)
class FileDrift:
    """One file's drift: findings per audit category, and functions whose code changed since described."""
    counts: Dict[str, int] = field(default_factory=dict)
    changed: Tuple[str, ...] = ()


# ============================================================================
# Pure Functions
# ============================================================================

def drift_summary(drift: FileDrift) -> str:
    """Pure: A file's drift on one line, '' when there is none."""
    counts = ', '.join(f"{category}={count}" for category, count in sorted(drift.counts.items()) if count)
    names = ', '.join(drift.changed[:_NAMES_SHOWN])
    more = len(drift.changed) - _NAMES_SHOWN
    changed = f"code changed since described: {names}" + (f" and {more} more" if more > 0 else '') if names else ''
    return '; '.join(part for part in (counts, changed) if part)


def build_audit_drift_reminders(relative_path: str, drift: FileDrift) -> Tuple[Dict[str, str], ...]:
    """
    Pure: The audit_drift reminder for a file whose tracking is behind its
    code, or () when it is not (which clears an earlier reminder).
    """
    summary = drift_summary(drift)
    if not summary:
        return ()
    return (create_reminder(
        REMINDER_AUDIT_DRIFT,
        SEVERITY_WARNING,
        relative_path,
        f"Tracking drift after this change: {summary}. audit_tracking(paths=['{relative_path}']) "
        "lists it with IDs; fix with apply_audit_fixes(report=..., apply=[...]) or reconcile_paths, "
        "and descriptions with update_function.",
    ),)


def finding_path(item: Mapping[str, Any], function_paths: Mapping[int, Optional[str]]) -> Optional[str]:
    """Pure: The file a finding belongs to: its calling function's for an edge, else the one it names."""
    source = item.get('source_function_id')
    return function_paths.get(source) if source is not None else item.get('path')


def drift_by_path(
    findings: Mapping[str, Iterable[Mapping[str, Any]]],
    counted: FrozenSet[str],
    function_paths: Mapping[int, Optional[str]],
) -> Dict[str, Dict[str, int]]:
    """Pure: path -> {category -> findings}, for the counted categories."""
    out: Dict[str, Dict[str, int]] = {}
    for category in counted:
        for item in findings.get(category, ()):
            path = finding_path(item, function_paths)
            if path is not None:
                here = out.setdefault(path, {})
                here[category] = here.get(category, 0) + 1
    return out


def reminder_age(reminder: Mapping[str, Any], now: float) -> float:
    """Pure: Seconds since a reminder was written (unreadable timestamp: very old)."""
    try:
        return now - calendar.timegm(time.strptime(str(reminder.get('timestamp')), '%Y-%m-%dT%H:%M:%SZ'))
    except ValueError:
        return float('inf')


def due_files(
    reminders: Tuple[Dict[str, str], ...],
    announced: FrozenSet[str],
    now: float,
    settle: float = SETTLE_SECONDS,
) -> Tuple[str, ...]:
    """Pure: Files whose drift has settled and was not announced yet."""
    return tuple(dict.fromkeys(
        r['file'] for r in reminders
        if r.get('type') == REMINDER_AUDIT_DRIFT and r.get('file') and r['file'] not in announced
        and reminder_age(r, now) >= settle
    ))


def drift_notice_text(found: Mapping[str, FileDrift]) -> Optional[str]:
    """Pure: The one line about drifted files a tool result carries, or None."""
    drifted = tuple((path, drift_summary(drift)) for path, drift in found.items() if drift_summary(drift))
    if not drifted:
        return None
    shown = '; '.join(f"{path} ({summary})" for path, summary in drifted[:_FILES_SHOWN])
    more = f"; and {len(drifted) - _FILES_SHOWN} more" if len(drifted) > _FILES_SHOWN else ''
    paths = ', '.join(f"'{path}'" for path, _ in drifted)
    return (f"WATCHDOG (said once): tracking is behind the code in {shown}{more}. "
            f"Bring it up to date now: audit_tracking(paths=[{paths}]) lists it with IDs.")


# ============================================================================
# Effects
# ============================================================================

def _effect_can_check(project_root: str, relative_path: str) -> bool:
    """Effect: Whether a file can be compared in full: Python, or a language whose reader a person approved."""
    if detect_language(relative_path) == 'python':
        return True
    from ..helpers.catalog.reader_config import _effect_is_approved, _effect_language_readers, reader_for_path
    try:
        reader = reader_for_path(_effect_language_readers(project_root)[0], relative_path)
        return reader is not None and _effect_is_approved(project_root, reader)
    except Exception:
        return False


def _effect_files_drift(project_root: str, paths: Iterable[str]) -> Dict[str, FileDrift]:
    """
    Effect: The current drift of each file, from one audit of all of them.

    Files that could not be judged are absent. Never raises: a database that is
    briefly unreadable gives nothing.
    """
    wanted = tuple(dict.fromkeys(paths))
    if not wanted:
        return {}
    try:
        from ..helpers.audit.code_index import build_code_index, build_scope_request
        from ..helpers.audit.descriptions_audit import changed_since_described
        from ..helpers.audit.functions_audit import run_function_audit
        from ..helpers.audit.interactions_audit import run_interaction_audit
        from ..helpers.audit.reports import CATEGORY_LEVELS

        index, _ = build_code_index(project_root, build_scope_request(paths=list(wanted)))
        if index is None:
            return {}
        counted = frozenset(c for c, level in CATEGORY_LEVELS.items() if level == 'block') | DRIFT_WARNINGS
        file_paths = {f['id']: f['path'] for f in index.snapshot.files}
        function_paths = {f['id']: file_paths.get(f['file_id']) for f in index.snapshot.functions}
        counts = drift_by_path(
            {**run_function_audit(index), **run_interaction_audit(index)}, counted, function_paths)
        changed = changed_since_described(index)
        unjudged = {f.path for f in index.files if f.fidelity not in ('full', 'missing')}
        return {path: FileDrift(counts=counts.get(path, {}), changed=changed.get(path, ()))
                for path in wanted if path not in unjudged}
    except Exception:
        return {}


def _effect_refresh_drift(project_root: str, reminders_path: str, paths: Iterable[str]) -> Dict[str, FileDrift]:
    """Effect: Re-check files and replace their audit_drift reminders; returns what was found."""
    found = _effect_files_drift(project_root, paths)
    for path, drift in found.items():
        _effect_replace_file_reminders(
            reminders_path, REMINDER_AUDIT_DRIFT, path, build_audit_drift_reminders(path, drift))
    return found


def _effect_drifted_files(project_root: str) -> FrozenSet[str]:
    """Effect: Files that hold an audit_drift reminder now."""
    return frozenset(reminder_files(_effect_read_reminders(get_reminders_path(project_root)), REMINDER_AUDIT_DRIFT))


def _effect_drift_notice(
    project_root: str,
    announced: FrozenSet[str],
    now: Optional[float] = None,
) -> Tuple[Optional[str], FrozenSet[str]]:
    """
    Effect: The line to add to a tool result about settled drift nobody was
    told about, after checking that it is still there.

    Args:
        project_root: Absolute project root
        announced: Files already announced; one is forgotten once its drift is
            gone, so new drift in it is announced again
        now: Current time (default: the clock)

    Returns:
        (text or None, the updated announced set)
    """
    reminders_path = get_reminders_path(project_root)
    reminders = _effect_read_reminders(reminders_path)
    known = announced & frozenset(reminder_files(reminders, REMINDER_AUDIT_DRIFT))
    due = due_files(reminders, known, time.time() if now is None else now)
    if not due:
        return (None, known)
    found = _effect_refresh_drift(project_root, reminders_path, due)
    return (drift_notice_text(found), known | frozenset(p for p, drift in found.items() if drift_summary(drift)))
