"""
AIMFP Helper Functions - Call Edges and Type Links from Language Readers

A reader has already resolved every used name to the file that defines it, so
no imports are followed here: tracked functions are matched by path and name.
The crediting rule is the one Python has (callgraph.fold_untracked_helpers):
what an untracked helper uses belongs to the tracked functions of its file
that reach it, and a tracked helper ends the walk.
"""

import os
from typing import Any, Callable, Dict, FrozenSet, List, Tuple

from .callgraph import CallEdges, TrackedIndex
from .reader_format import ReadDeclaration, ReadFile, declaration_named


# ============================================================================
# Pure Functions
# ============================================================================

def credited_uses(
    read: ReadFile,
    declaration: ReadDeclaration,
    tracked: FrozenSet[str],
) -> Tuple[Tuple[str, str, str], ...]:
    """
    Pure: (path, name, via) of everything a tracked declaration uses, itself or
    through the untracked top-level declarations of its file (what a nested one
    uses is already listed on the function around it). via is 'call' or
    'reference', with ' via <helper>' when a helper makes the use. One entry
    per target: a call beats a reference, its own beats a helper's.

    Args:
        read: The file as its reader describes it
        declaration: The tracked declaration
        tracked: Names of the file's tracked functions
    """
    seen, pending = {declaration.function.name}, [(declaration, '')]
    found: List[Tuple[str, str, str]] = []
    while pending:
        current, suffix = pending.pop(0)
        for use in current.uses:
            found.append((use.path, use.name, ('call' if use.how == 'call' else 'reference') + suffix))
            if use.path == read.path and use.name not in seen and use.name not in tracked:
                seen.add(use.name)
                helper = declaration_named(read, use.name)
                if helper is not None and not helper.function.is_nested:
                    pending.append((helper, f' via {use.name}'))
    rank = {'call': 0, 'reference': 1}
    best: Dict[Tuple[str, str], str] = {}
    for path, name, via in sorted(found, key=lambda f: (' via ' in f[2], rank[f[2].split(' ')[0]])):
        best.setdefault((path, name), via)
    return tuple((path, name, via) for (path, name), via in best.items())


def supplies_uses(read: ReadFile) -> bool:
    """Pure: Whether a file's calls can be compared: it was read, and its reader supplies uses."""
    return read.error is None and 'uses' in read.provides


def reader_call_edges(
    reads: Dict[str, ReadFile],
    tracked: TrackedIndex,
    include_caller: Callable[[str], bool],
) -> CallEdges:
    """
    Pure: The call edges of the tracked functions in the accepted files, in the
    shape build_call_edges gives for Python.

    Args:
        reads: What the readers said, by path
        tracked: query_tracked_functions / tracked_index_from_snapshot
        include_caller: Which calling files to resolve
    """
    by_file, _by_name, _id_to_path, _paths = tracked
    edges: List[Tuple[Any, ...]] = []
    edge_via: List[str] = []
    self_edges: set = set()
    callers = tuple(p for p in sorted(reads) if include_caller(p) and by_file.get(p) and supplies_uses(reads[p]))
    for path in callers:
        names = frozenset(by_file[path])
        for caller, source_id in by_file[path].items():
            declaration = declaration_named(reads[path], caller)
            if declaration is None:
                continue
            for target_path, name, via in credited_uses(reads[path], declaration, names):
                target_id = by_file.get(target_path, {}).get(name)
                if target_id == source_id:
                    self_edges.add(source_id)
                elif target_id is not None:
                    verb = 'calls' if via.startswith('call') else 'references'
                    helper = via.partition(' via ')[2]
                    edges.append((source_id, target_id, 'call',
                                  f"{caller} {verb} {name} ({os.path.basename(target_path)})"
                                  + (f" via {helper}" if helper else '')))
                    edge_via.append(via)
    return CallEdges(
        edges=tuple(edges), resolved_by={'reader': len(edges)} if edges else {}, unresolved=(),
        files_analyzed=len(callers), edge_via=tuple(edge_via), self_edges=frozenset(self_edges),
    )


def stale_reader_calls(
    rows: Tuple[Dict[str, Any], ...],
    read: ReadFile,
    found: CallEdges,
    reads: Dict[str, ReadFile],
) -> Tuple[Dict[str, Any], ...]:
    """
    Pure: Tracked 'call' edges of one file's functions that the code no longer
    makes. Callers gone from the source, and targets no reader describes, are
    left out: neither proves an edge stale.

    Args:
        rows: {id, source_id, target_id, source_name, target_name, target_path} rows
        read: The calling file
        found: reader_call_edges covering that file
        reads: Every file the readers described
    """
    if not supplies_uses(read):
        return ()
    made = {(edge[0], edge[1]) for edge in found.edges}
    return tuple(
        row for row in rows
        if (row['source_id'], row['target_id']) not in made
        and not (row['source_id'] == row['target_id'] and row['source_id'] in found.self_edges)
        and declaration_named(read, row['source_name']) is not None
        and row['target_path'] in reads and reads[row['target_path']].error is None
    )


def merge_call_edges(first: CallEdges, second: CallEdges) -> CallEdges:
    """Pure: Two edge sets of different callers as one."""
    def both(name: str) -> Dict[Any, Any]:
        return {**getattr(first, name), **getattr(second, name)}

    return CallEdges(
        edges=first.edges + second.edges,
        resolved_by=both('resolved_by'),
        unresolved=first.unresolved + second.unresolved,
        files_analyzed=first.files_analyzed + second.files_analyzed,
        edge_via=first.edge_via + second.edge_via,
        self_edges=first.self_edges | second.self_edges,
        loose_names=both('loose_names'),
        value_calls=both('value_calls'),
    )


def signature_types(declaration: ReadDeclaration) -> Tuple[Tuple[str, str, bool, bool], ...]:
    """Pure: (path, name, in parameters, in returns) of each type a declaration's signature names."""
    return tuple(
        (use.path, use.name, 'parameters' in use.where, 'returns' in use.where)
        for use in declaration.types if use.where & {'parameters', 'returns'}
    )
