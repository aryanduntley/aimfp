"""
AIMFP Helper Functions - Audit Checks on Language Reader Output

The two checks that differ from Python once a reader has described a file:
interactions and type links. A reader names each target's defining file
itself, so there is no import resolution and no ambiguity: a tracked edge the
code does not make is stale, unless its target lies where the reader cannot
see. Every other check (missing, stale and incomplete rows, parameters,
descriptions) runs on the shared records in functions_audit and
descriptions_audit.

Python needs far more evidence to call an edge stale (interactions_audit),
because AIMFP resolves its names from syntax alone.
"""

from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from ..catalog.callgraph import CallEdges
from ..catalog.reader_format import ReadFile, declaration_named
from ..catalog.reader_graph import signature_types, supplies_uses
from .code_index import CodeIndex


# ============================================================================
# Pure Functions
# ============================================================================

def reader_caller_paths(index: CodeIndex) -> FrozenSet[str]:
    """Pure: In-scope tracked files whose calls a reader supplied."""
    return frozenset(
        f.path for f in index.files
        if f.file_id is not None and f.path in index.reads and supplies_uses(index.reads[f.path])
    )


def unseen_reason(
    reads: Dict[str, ReadFile],
    target_path: Optional[str],
    target_name: str,
) -> Optional[str]:
    """
    Pure: Why an edge the reader did not find may still be real, or None when
    it is stale. The reader sees only its own language's files.
    """
    read = reads.get(target_path or '')
    if read is None:
        return (f"{target_name} is in a file this language's reader does not describe; "
                "verify by reading, then mark is_indirect or delete")
    if read.error is not None:
        return f"{target_name}'s file could not be read ({read.error})"
    return None


def classify_reader_interactions(
    index: CodeIndex,
    expected: CallEdges,
) -> Dict[str, Tuple[Dict[str, Any], ...]]:
    """
    Pure: classify_interactions for the callers a reader described: the same
    categories in the same shape.

    Args:
        index: The audit's code index
        expected: Edges the code makes; those of other callers are ignored
    """
    callers = reader_caller_paths(index)
    paths = {row['id']: row['path'] for row in index.snapshot.files}
    functions = {fn['id']: (fn['name'], paths.get(fn['file_id'])) for fn in index.snapshot.functions}
    in_scope = {fid for fid, (_, path) in functions.items() if path in callers}
    made = {(src, tgt): (desc, via) for (src, tgt, _kind, desc), via in zip(expected.edges, expected.edge_via)
            if src in in_scope}
    tracked = tuple(e for e in index.snapshot.interactions if e['source_function_id'] in in_scope)
    present = {(e['source_function_id'], e['target_function_id']) for e in tracked}

    def ends(source_id: int, target_id: int) -> Dict[str, Any]:
        source, target = functions.get(source_id, (None, None)), functions.get(target_id, (None, None))
        return {'source_function_id': source_id, 'source': source[0], 'source_path': source[1],
                'target_function_id': target_id, 'target': target[0], 'target_path': target[1]}

    out: Dict[str, List[Dict[str, Any]]] = {
        'missing': [{**ends(src, tgt), 'interaction_type': 'call', 'description': desc, 'via': via}
                    for (src, tgt), (desc, via) in sorted(made.items()) if (src, tgt) not in present],
        'stale': [], 'unconfirmed': [], 'indirect': [], 'non_call': [], 'orphaned': [],
    }
    for edge in tracked:
        pair = (edge['source_function_id'], edge['target_function_id'])
        where = ends(*pair)
        if edge['interaction_type'] != 'call' or edge['is_indirect']:
            out['indirect' if edge['is_indirect'] else 'non_call'].append({
                'interaction_id': edge['id'], 'source': where['source'], 'target': where['target'],
                'interaction_type': edge['interaction_type']})
            continue
        if pair in made or (pair[0] == pair[1] and pair[0] in expected.self_edges):
            continue
        finding = {'interaction_id': edge['id'], **where,
                   'interaction_type': edge['interaction_type'], 'description': edge['description']}
        if declaration_named(index.reads[where['source_path']], where['source']) is None:
            out['orphaned'].append(finding)
            continue
        reason = unseen_reason(index.reads, where['target_path'], where['target'])
        out['stale' if reason is None else 'unconfirmed'].append(
            finding if reason is None else {**finding, 'reason': reason})
    return {category: tuple(items) for category, items in out.items()}


def reader_type_uses(
    read: ReadFile,
    function_rows: Tuple[Dict[str, Any], ...],
    type_by_file: Dict[str, Dict[str, int]],
) -> Tuple[Tuple[int, Dict[str, Any], bool, bool, Optional[str]], ...]:
    """
    Pure: (type id, function row, in parameters, in returns, return type) for
    every tracked type a tracked function's signature names.

    Args:
        type_by_file: path -> {type name -> type id} of every tracked type
    """
    if read.error is not None or 'type_links' not in read.provides:
        return ()
    return tuple(
        (type_by_file[path][name], row, in_params, in_returns, (declaration.function.returns or {}).get('type'))
        for row in function_rows
        for declaration in (declaration_named(read, row['name']),) if declaration is not None
        for path, name, in_params, in_returns in signature_types(declaration)
        if name in type_by_file.get(path, {})
    )
