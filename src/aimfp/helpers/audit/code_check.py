"""
AIMFP Helper Functions - Code Check at Recording Time

What finalize_* and update_* report about the code just recorded: the calls it
makes and the tracked types it names that are not recorded, what the file
defines that nobody tracks, and a file with no module or flow. The audit finds
the same things later; saying it while the code is fresh is what keeps them
from reaching the audit.

It only reports. Whether an edge or a link belongs in the tracking is for the
AI to decide, so rows come ready to pass on and nothing is written here.

It must be fast enough to run on every finalize, so it covers the recorded
files plus those linked to the work item in progress (an edge to a function
finalized after its caller is still caught), and parses only what those
import. An import chain it does not follow to its end hides an edge from this
check, never from the audit. For the same reason it never calls anything
stale.
"""

import sqlite3
from typing import Any, Dict, Final, FrozenSet, Iterable, Optional, Tuple

from ..utils import _open_project_connection
from ..catalog.callgraph import CallEdges, build_call_edges
from ..catalog.reader_graph import merge_call_edges, reader_call_edges
from ..project.structure_health import compute_structure_gaps, query_structure_rows
from ..project.task_files import WorkItemRef, query_current_focus_row, query_task_file_rows
from .code_index import (
    TASK_TYPE_TABLES, CodeIndex, FileFacts, ScopeRequest, build_code_index, coverage_gap, tracked_index_from_snapshot,
)
from .functions_audit import missing_type_links_of, names_defined
from .interactions_audit import caller_paths
from .reader_audit import reader_caller_paths


# Rows listed per kind; a longer list says how many more there are.
CHECK_LIST_CAP: Final[int] = 40


# ============================================================================
# Pure Functions
# ============================================================================

def unrecorded_calls(index: CodeIndex, found: CallEdges, function_ids: FrozenSet[int]) -> Tuple[Tuple[Any, ...], ...]:
    """
    Pure: Calls the code makes from or to the given functions that no
    interaction records, as rows for add_interactions.
    """
    recorded = {(e['source_function_id'], e['target_function_id']) for e in index.snapshot.interactions}
    return tuple(
        edge for edge in found.edges
        if (edge[0] in function_ids or edge[1] in function_ids) and (edge[0], edge[1]) not in recorded
    )


def untracked_in(facts: FileFacts, functions: FrozenSet[str], types: FrozenSet[str]) -> Dict[str, Tuple[str, ...]]:
    """Pure: {functions, types}: public names a fully read file defines that are not tracked (empty ones left out)."""
    if facts.fidelity != 'full':
        return {}
    found = {
        'functions': tuple(f.name for f in facts.entities.functions if not f.is_private and f.name not in functions),
        'types': tuple(t.name for t in facts.entities.types if not t.is_private and t.name not in types),
    }
    return {kind: names for kind, names in found.items() if names}


def capped_rows(rows: Tuple[Any, ...], cap: int = CHECK_LIST_CAP) -> Any:
    """Pure: Rows as a list, or {rows, more} when there are more than the cap."""
    return list(rows) if len(rows) <= cap else {'rows': list(rows[:cap]), 'more': len(rows) - cap}


def file_check(index: CodeIndex, file_ids: FrozenSet[int], gaps: Dict[str, Tuple[Dict[str, Any], ...]]) -> Dict[str, Any]:
    """
    Pure: What finalize_file(s) reports: untracked public functions and types,
    and files with no flow or outside the module whose folder they are in.

    Args:
        gaps: compute_structure_gaps output
    """
    names = {
        table: {fid: frozenset(r['name'] for r in rows if r['file_id'] == fid) for fid in file_ids}
        for table, rows in (('functions', index.snapshot.functions), ('types', index.snapshot.types))
    }
    untracked = tuple(
        {'path': f.path, **found}
        for f in index.files if f.file_id in file_ids
        for found in (untracked_in(f, names['functions'][f.file_id], names['types'][f.file_id]),) if found
    )
    return {
        'untracked': capped_rows(untracked),
        'outside_module': [{'file_id': g['id'], 'path': g['path'], 'module_path': g['module_path']}
                           for g in gaps['files_outside_module'] if g['id'] in file_ids],
        'without_flow': [{'file_id': g['id'], 'path': g['path']}
                         for g in gaps['files_without_flow'] if g['id'] in file_ids],
    }


def function_check(index: CodeIndex, found: CallEdges, function_ids: FrozenSet[int]) -> Dict[str, Any]:
    """Pure: What finalizing or updating functions reports: their unrecorded calls and type links."""
    return {
        'missing_interactions': capped_rows(unrecorded_calls(index, found, function_ids)),
        'missing_type_links': capped_rows(tuple(
            link for link in missing_type_links_of(index) if link['function_id'] in function_ids)),
    }


def type_check(index: CodeIndex, type_ids: FrozenSet[int]) -> Dict[str, Any]:
    """Pure: What finalizing or updating types reports: names their file does not define, and unrecorded links."""
    defined = {f.file_id: names_defined(f, index.trees.get(f.path)) for f in index.files
               if f.fidelity == 'full' and 'types' not in f.unprovided}
    return {
        'not_in_source': [
            {'type_id': t['id'], 'name': t['name']} for t in index.snapshot.types
            if t['id'] in type_ids and t['file_id'] in defined and t['name'] not in defined[t['file_id']]],
        'missing_type_links': capped_rows(tuple(
            link for link in missing_type_links_of(index) if link['type_id'] in type_ids)),
    }


def unread_files(index: CodeIndex, file_ids: FrozenSet[int]) -> Tuple[str, ...]:
    """Pure: 'path: why' for each recorded file this check could not read in full."""
    return tuple(f"{f.path}: {gap[1]}" for f in index.files if f.file_id in file_ids
                 for gap in (coverage_gap(f),) if gap is not None)


# ============================================================================
# Effects
# ============================================================================

def _effect_focus_file_ids(conn: sqlite3.Connection) -> Tuple[int, ...]:
    """Effect: Files linked to the work item in progress (none when nothing is)."""
    row = query_current_focus_row(conn)
    if row is None:
        return ()
    ref = WorkItemRef(TASK_TYPE_TABLES[row['item_type']], row['id'])
    return tuple(r['id'] for r in query_task_file_rows(conn, ref))


def code_edges(index: CodeIndex) -> CallEdges:
    """Effect (reads no files): the calls the in-scope files make, any language."""
    tracked = tracked_index_from_snapshot(index.snapshot)
    return merge_call_edges(
        build_call_edges(index.project_root, tracked, caller_paths(index).__contains__, trees=index.trees),
        reader_call_edges(index.reads, tracked, reader_caller_paths(index).__contains__))


def check_recorded_code(
    project_root: str,
    file_ids: Iterable[Optional[int]] = (),
    function_ids: Iterable[int] = (),
    type_ids: Iterable[int] = (),
) -> Optional[Dict[str, Any]]:
    """
    Effect: Compare what was just recorded with the code. Reads only, and never
    raises: a check that fails must not turn a successful finalize into an error.

    Pass exactly one kind: functions or types with the files they are in, or
    files alone.

    Args:
        project_root: Absolute project root
        file_ids: Files recorded, or the files of the functions/types recorded
        function_ids: Functions finalized or updated
        type_ids: Types finalized or updated

    Returns:
        Only the kinds with something in them (missing_interactions,
        missing_type_links, untracked, outside_module, without_flow,
        not_in_source, not_checked), or None when there is nothing to say
    """
    files = frozenset(f for f in file_ids if f is not None)
    if not files:
        return None
    functions, types = frozenset(function_ids), frozenset(type_ids)
    try:
        conn = _open_project_connection(project_root)
        try:
            linked = _effect_focus_file_ids(conn)
            gaps = compute_structure_gaps(query_structure_rows(conn)) if not (functions or types) else {}
        finally:
            conn.close()
        index, error = build_code_index(
            project_root, ScopeRequest(file_ids=tuple(sorted(files | frozenset(linked)))), whole_graph=False)
        if index is None:
            return {'not_checked': [error]}
        found = (function_check(index, code_edges(index), functions) if functions
                 else type_check(index, types) if types else file_check(index, files, gaps))
        said = {**found, 'not_checked': list(unread_files(index, files))}
        return {kind: rows for kind, rows in said.items() if rows} or None
    except Exception as exc:
        return {'not_checked': [f"the check itself failed: {exc}"]}
