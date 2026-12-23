"""
AIMFP Helper Functions - Project Functions (Part 1)

Function reservation, finalization, and lookup operations for project database.
Implements reserve/finalize pattern for rename-proof ID-based function tracking.

All functions are pure FP - immutable data, explicit parameters, Result types.
Database operations isolated as effects with clear naming conventions.

Helpers in this file:
- reserve_function: Reserve function ID before creation
- reserve_functions: Reserve multiple function IDs (batch)
- finalize_function: Finalize reserved function after creation
- finalize_functions: Finalize multiple functions (batch)
- get_function_by_name: Very high-frequency name lookup
"""

import sqlite3
from dataclasses import dataclass
from typing import Optional, List, Tuple, Dict, Any

from ..utils import get_return_statements, encode_json_field, decode_json_layers
from .note_refs import NoteRef, query_note_refs, note_ref_return_statements
from ..shared.return_gates import gate_return_statements
from ..shared.slugs import mint_slug
from ..shared.fts_query import (
    tokenize_search_terms, build_fts_match_expression, build_like_clause,
    DEFAULT_SEARCH_LIMIT, validate_result_limit, cap_results,
)

# Import common project utilities (DRY principle)
from ._common import (
    _open_connection,
    _check_file_exists,
    get_cached_project_root,
    _open_project_connection,
    function_name_warnings,
    function_signature_warnings,
    recorded_code_check,
    record_source_hashes,
    resolve_file_ref,
    strip_dot_slash,
)

from .files_2 import update_file_timestamp


# ============================================================================
# Data Structures (Immutable)
# ============================================================================

@dataclass(frozen=True)
class FunctionRecord:
    """Immutable function record from database."""
    id: int
    name: str
    file_id: int
    purpose: Optional[str]
    parameters: Any  # list of {name, type, required, default, description, kind} (normalize_recorded_parameters)
    returns: Any  # decoded JSON
    is_reserved: bool
    id_in_name: bool
    file_name: Optional[str]  # From JOIN with files table
    file_path: Optional[str]  # From JOIN with files table
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ReserveResult:
    """Result of function reservation operation."""
    success: bool
    id: Optional[int] = None
    is_reserved: Optional[bool] = None
    error: Optional[str] = None
    return_statements: Tuple[str, ...] = ()  # AI guidance for next steps
    file_id: Optional[int] = None  # the file the function is recorded in
    file_path: Optional[str] = None  # its path, to catch a wrong file_id at once


@dataclass(frozen=True)
class ReserveBatchResult:
    """Result of batch function reservation."""
    success: bool
    ids: Tuple[int, ...] = ()
    error: Optional[str] = None
    return_statements: Tuple[str, ...] = ()  # AI guidance for next steps
    functions: Tuple[Dict[str, Any], ...] = ()  # {id, name, file_id, file_path} per input, in order


@dataclass(frozen=True)
class FinalizeResult:
    """Result of function finalization operation."""
    success: bool
    function_id: Optional[int] = None
    file_id: Optional[int] = None
    error: Optional[str] = None
    warnings: Tuple[str, ...] = ()  # e.g. name not found in the file's source
    code_check: Optional[Dict[str, Any]] = None  # what the code has that is not recorded yet; None = nothing
    return_statements: Tuple[str, ...] = ()  # AI guidance for next steps


@dataclass(frozen=True)
class FinalizeBatchResult:
    """Result of batch function finalization."""
    success: bool
    finalized_ids: Tuple[int, ...] = ()
    error: Optional[str] = None
    warnings: Tuple[str, ...] = ()  # e.g. names not found in their files' source
    code_check: Optional[Dict[str, Any]] = None  # what the code has that is not recorded yet; None = nothing
    return_statements: Tuple[str, ...] = ()  # AI guidance for next steps


@dataclass(frozen=True)
class FunctionQueryResult:
    """Result of function lookup that may return multiple matches (e.g. by name)."""
    success: bool
    functions: Tuple[FunctionRecord, ...] = ()
    total_count: int = 0
    error: Optional[str] = None
    notes: Tuple[NoteRef, ...] = ()
    return_statements: Tuple[str, ...] = ()


# ============================================================================
# Pure Helper Functions
# ============================================================================

def validate_function_id_in_name(name: str, function_id: int) -> bool:
    """
    Validate that function name contains _id_{function_id} pattern.

    Pure function - no side effects, deterministic.

    Args:
        name: Function name to validate
        function_id: Expected function ID

    Returns:
        True if pattern found, False otherwise

    Example:
        >>> validate_function_id_in_name("calculate_sum_id_42", 42)
        True
        >>> validate_function_id_in_name("calculate_sum", 42)
        False
    """
    expected_pattern = f"_id_{function_id}"
    return expected_pattern in name


def serialize_params(params: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    """
    Pure: Serialize parameters for the functions.parameters column.

    Delegates to encode_json_field, so a caller passing already-encoded JSON
    text is stored once, never as a JSON string wrapping JSON.

    Args:
        params: List of parameter objects, pre-encoded JSON text, or None

    Returns:
        JSON string or None
    """
    return encode_json_field(params)

def serialize_returns(returns: Optional[Dict[str, Any]]) -> Optional[str]:
    """
    Pure: Serialize a return specification for the functions.returns column.

    Delegates to encode_json_field (see serialize_params).

    Args:
        returns: Return value specification, pre-encoded JSON text, or None

    Returns:
        JSON string or None
    """
    return encode_json_field(returns)

def decoded_function_fields(parameters: Any, returns: Any) -> Tuple[Any, Any]:
    """
    Pure: (parameters, returns) of a functions row as parsed JSON in one shape.

    Parameters go through normalize_recorded_parameters, so every caller sees
    a list of {name, type, required, default, description, kind} whatever
    shape was stored; returns are decoded (JSON wrapped in JSON included).
    """
    from ..catalog.extract import normalize_recorded_parameters  # catalog imports project: no top-level import
    return (normalize_recorded_parameters(parameters), decode_json_layers(returns))


def normalize_function_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Pure: A functions row dict with parameters/returns decoded (decoded_function_fields)."""
    if 'parameters' not in row and 'returns' not in row:
        return row
    parameters, returns = decoded_function_fields(row.get('parameters'), row.get('returns'))
    return {**row,
            **({'parameters': parameters} if 'parameters' in row else {}),
            **({'returns': returns} if 'returns' in row else {})}


def row_to_function_record(
    row: sqlite3.Row,
    include_details: bool = True,
    details_only: bool = False
) -> FunctionRecord:
    """
    Convert database row to immutable FunctionRecord.

    Pure function - deterministic mapping. Handles optional file_name/file_path
    fields that are present when query includes JOIN with files table.
    parameters and returns come back parsed (decoded_function_fields).

    Args:
        row: SQLite row object
        include_details: If False, omit purpose/parameters/returns (lightweight listing)
        details_only: If True, return only id/name + purpose/parameters/returns (for when AI already has the rest)

    Returns:
        Immutable FunctionRecord
    """
    keys = row.keys()
    parameters, returns = decoded_function_fields(row["parameters"], row["returns"])

    if details_only:
        return FunctionRecord(
            id=row["id"],
            name=row["name"],
            file_id=row["file_id"],
            purpose=row["purpose"],
            parameters=parameters,
            returns=returns,
            is_reserved=False,
            id_in_name=False,
            file_name=None,
            file_path=None,
            created_at="",
            updated_at=""
        )

    return FunctionRecord(
        id=row["id"],
        name=row["name"],
        file_id=row["file_id"],
        purpose=row["purpose"] if include_details else None,
        parameters=parameters if include_details else None,
        returns=returns if include_details else None,
        is_reserved=bool(row["is_reserved"]),
        id_in_name=bool(row["id_in_name"]),
        file_name=row["file_name"] if "file_name" in keys else None,
        file_path=row["file_path"] if "file_path" in keys else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"]
    )


# ============================================================================
# Database Effect Functions
# ============================================================================

def _reserve_function_effect(
    conn: sqlite3.Connection,
    name: str,
    file_id: int,
    purpose: Optional[str],
    params_json: Optional[str],
    returns_json: Optional[str],
    id_in_name: bool = True
) -> int:
    """
    Effect: Insert reserved function into database.

    Args:
        conn: Database connection
        name: Preliminary function name
        file_id: File ID where function will be defined
        purpose: Function purpose
        params_json: Parameters JSON string
        returns_json: Returns JSON string
        id_in_name: Whether function name will contain _id_XX pattern (default True)

    Returns:
        Reserved function ID
    """
    cursor = conn.execute(
        """
        INSERT INTO functions (entity_key, name, file_id, purpose, parameters, returns, is_reserved, id_in_name)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (mint_slug("fn", name), name, file_id, purpose, params_json, returns_json, 1 if id_in_name else 0)
    )
    conn.commit()
    return cursor.lastrowid


def _reserve_functions_batch_effect(
    conn: sqlite3.Connection,
    functions: List[Tuple[str, int, Optional[str], Optional[str], Optional[str], bool]]
) -> Tuple[int, ...]:
    """
    Effect: Insert multiple reserved functions in transaction.

    Args:
        conn: Database connection
        functions: List of (name, file_id, purpose, params_json, returns_json, id_in_name) tuples

    Returns:
        Tuple of reserved function IDs in same order
    """
    cursor = conn.cursor()
    ids = []

    try:
        for name, file_id, purpose, params_json, returns_json, id_in_name in functions:
            cursor.execute(
                """
                INSERT INTO functions (entity_key, name, file_id, purpose, parameters, returns, is_reserved, id_in_name)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (mint_slug("fn", name), name, file_id, purpose, params_json, returns_json, 1 if id_in_name else 0)
            )
            ids.append(cursor.lastrowid)

        conn.commit()
        return tuple(ids)

    except Exception as e:
        conn.rollback()
        raise e


def _get_function_file_id(conn: sqlite3.Connection, function_id: int) -> Optional[int]:
    """
    Effect: Get file_id for function.

    Args:
        conn: Database connection
        function_id: Function ID

    Returns:
        File ID or None if not found
    """
    cursor = conn.execute(
        "SELECT file_id FROM functions WHERE id = ?",
        (function_id,)
    )
    row = cursor.fetchone()
    return row["file_id"] if row else None


def _finalize_function_effect(
    conn: sqlite3.Connection,
    function_id: int,
    name: str,
    purpose: Optional[str],
    params_json: Optional[str],
    returns_json: Optional[str]
) -> None:
    """
    Effect: Finalize reserved function in database.

    Args:
        conn: Database connection
        function_id: Reserved function ID
        name: Final function name with _id_xx suffix
        purpose: Function purpose
        params_json: Parameters JSON string
        returns_json: Returns JSON string
    """
    conn.execute(
        """
        UPDATE functions
        SET is_reserved = 0,
            name = ?,
            purpose = ?,
            parameters = ?,
            returns = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (name, purpose, params_json, returns_json, function_id)
    )
    conn.commit()


def _finalize_functions_batch_effect(
    conn: sqlite3.Connection,
    finalizations: List[Tuple[int, str, Optional[str], Optional[str], Optional[str]]]
) -> None:
    """
    Effect: Finalize multiple functions in transaction.

    Args:
        conn: Database connection
        finalizations: List of (function_id, name, purpose, params_json, returns_json) tuples
    """
    cursor = conn.cursor()

    try:
        for function_id, name, purpose, params_json, returns_json in finalizations:
            cursor.execute(
                """
                UPDATE functions
                SET is_reserved = 0,
                    name = ?,
                    purpose = ?,
                    parameters = ?,
                    returns = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (name, purpose, params_json, returns_json, function_id)
            )

        conn.commit()

    except Exception as e:
        conn.rollback()
        raise e


def _get_function_by_name_effect(
    conn: sqlite3.Connection,
    function_name: str
) -> List[sqlite3.Row]:
    """
    Effect: Query functions by name with file data via JOIN.

    Multiple functions can share the same name across different files
    (e.g., main() in multiple __main__.py files).

    Args:
        conn: Database connection
        function_name: Function name to look up

    Returns:
        List of row objects (empty if none found)
    """
    cursor = conn.execute(
        """SELECT f.*, fi.name AS file_name, fi.path AS file_path
        FROM functions f
        LEFT JOIN files fi ON f.file_id = fi.id
        WHERE f.name = ?""",
        (function_name,)
    )
    return cursor.fetchall()


# ============================================================================
# Public API Functions (MCP Tools)
# ============================================================================

def reserve_function(
    name: str,
    file_id: Optional[int] = None,
    purpose: Optional[str] = None,
    parameters: Optional[List[Dict[str, Any]]] = None,
    returns: Optional[Dict[str, Any]] = None,
    skip_id_naming: bool = False,
    project_root: Optional[str] = None,
    file_path: Optional[str] = None,
) -> ReserveResult:
    """
    Reserve function ID for naming before creation.

    Creates placeholder entry in functions table with is_reserved=1.
    Returns ID that should be embedded in function name: {name}_id_{id}

    Args:
        name: Preliminary function name (will have _id_xxx appended unless skip_id_naming=True)
        file_id: File ID where function will be defined (or give file_path)
        purpose: Function purpose (optional)
        parameters: Function parameters (optional)
        returns: Return value specification (optional)
        skip_id_naming: If True, skip ID embedding (for MCP tools that must have clean names)
        file_path: Project-relative path of the tracked file, instead of (or
            checked against) file_id

    Returns:
        ReserveResult with the reserved ID and the file it is recorded in

    Example:
        >>> result = reserve_function(
        ...     "calculate_sum",
        ...     file_id=42,
        ...     purpose="Add two numbers"
        ... )
        >>> result.success
        True
        >>> result.id
        99
        # Use result.id to create: calculate_sum_id_99 (unless skip_id_naming=True)
    """
    # Effect: open connection
    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        file_id, path, error = resolve_file_ref(conn, file_id, file_path)
        if error is not None:
            return ReserveResult(success=False, error=error)

        # Pure: serialize parameters and returns
        params_json = serialize_params(parameters)
        returns_json = serialize_returns(returns)

        # Effect: reserve function with id_in_name flag
        reserved_id = _reserve_function_effect(
            conn,
            name,
            file_id,
            purpose,
            params_json,
            returns_json,
            not skip_id_naming
        )

        # Success - fetch return statements from core database
        return_statements = get_return_statements("reserve_function")

        return ReserveResult(
            success=True,
            id=reserved_id,
            is_reserved=True,
            return_statements=return_statements,
            file_id=file_id,
            file_path=path,
        )

    finally:
        conn.close()


def reserve_functions(
    functions: List[Dict[str, Any]],
    project_root: Optional[str] = None
) -> ReserveBatchResult:
    """
    Reserve multiple function IDs at once.

    Creates placeholder entries for multiple functions in a single transaction.
    All reservations succeed or all fail (atomic operation).

    Args:
        functions: List of function objects with keys: name, file_id or file_path, purpose,
                   parameters, returns, skip_id_naming
                   skip_id_naming is optional (defaults to False) and controls per-function ID embedding

    Returns:
        ReserveBatchResult with success status and reserved IDs
        IDs correspond to input indices: functions[0] -> ids[0], functions[1] -> ids[1];
        functions repeats each as {id, name, file_id, file_path}

    Example:
        >>> functions = [
        ...     {"name": "add", "file_id": 42, "purpose": "Add numbers"},
        ...     {"name": "reserve_file", "file_id": 42, "skip_id_naming": True}  # MCP tool
        ... ]
        >>> result = reserve_functions(functions)
        >>> result.success
        True
        >>> result.ids
        (99, 100)
    """
    # Validate input
    if not functions:
        return ReserveBatchResult(
            success=False,
            error="Functions list cannot be empty"
        )

    # Effect: open connection
    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        # Resolve every function's file (by id, path, or both) before writing any
        files = tuple(resolve_file_ref(conn, f.get("file_id"), f.get("file_path")) for f in functions)
        failed = next(((f, err) for f, (_, _, err) in zip(functions, files) if err is not None), None)
        if failed is not None:
            return ReserveBatchResult(
                success=False,
                error=f"Function '{failed[0].get('name', '')}': {failed[1]}"
            )

        # Pure: prepare data for batch insert (with per-item skip_id_naming)
        batch_data = []
        for func, (file_id, _, _) in zip(functions, files):
            name = func.get("name", "")
            purpose = func.get("purpose")
            params_json = serialize_params(func.get("parameters"))
            returns_json = serialize_returns(func.get("returns"))
            skip_id_naming = func.get("skip_id_naming", False)
            id_in_name = not skip_id_naming
            batch_data.append((name, file_id, purpose, params_json, returns_json, id_in_name))

        # Effect: reserve all functions in transaction
        reserved_ids = _reserve_functions_batch_effect(conn, batch_data)

        # Success - fetch return statements from core database
        return_statements = get_return_statements("reserve_functions")

        return ReserveBatchResult(
            success=True,
            ids=reserved_ids,
            return_statements=return_statements,
            functions=tuple(
                {'id': fid, 'name': func.get("name", ""), 'file_id': file_id, 'file_path': path}
                for fid, func, (file_id, path, _) in zip(reserved_ids, functions, files)
            ),
        )

    except Exception as e:
        return ReserveBatchResult(
            success=False,
            error=f"Batch reservation failed: {str(e)}"
        )

    finally:
        conn.close()


def finalize_function(
    function_id: int,
    name: str,
    file_id: int,
    purpose: Optional[str] = None,
    parameters: Optional[List[Dict[str, Any]]] = None,
    returns: Optional[Dict[str, Any]] = None,
    skip_id_naming: bool = False,
    project_root: Optional[str] = None
) -> FinalizeResult:
    """
    Finalize reserved function after creation.

    Sets is_reserved=0 to mark function as finalized.
    Automatically updates file timestamp.

    Args:
        function_id: Reserved function ID
        name: Final function name with _id_xx suffix (unless skip_id_naming=True)
        file_id: File ID
        purpose: Function purpose (optional)
        parameters: Function parameters (optional)
        returns: Return value specification (optional)
        skip_id_naming: If True, skip ID pattern validation (for MCP tools)

    Returns:
        FinalizeResult with success status and function_id

    Example:
        >>> # After writing calculate_sum_id_99 in code
        >>> result = finalize_function(
        ...     function_id=99,
        ...     name="calculate_sum_id_99",
        ...     file_id=42,
        ...     purpose="Add two numbers"
        ... )
        >>> result.success
        True
    """
    # Validate name contains _id_{function_id} pattern (unless skipped)
    if not skip_id_naming and not validate_function_id_in_name(name, function_id):
        return FinalizeResult(
            success=False,
            error=f"Function name must contain '_id_{function_id}' pattern"
        )

    # Pure: serialize parameters and returns
    params_json = serialize_params(parameters)
    returns_json = serialize_returns(returns)

    # Effect: open connection
    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        # Check if file exists
        if not _check_file_exists(conn, file_id):
            return FinalizeResult(
                success=False,
                error=f"File with ID {file_id} not found"
            )

        # Validation gate: merge new values with existing DB values, reject if still null
        row = conn.execute(
            "SELECT purpose, parameters, returns FROM functions WHERE id = ?",
            (function_id,)
        ).fetchone()
        if row is None:
            return FinalizeResult(
                success=False,
                error=f"Function with ID {function_id} not found"
            )

        final_purpose = purpose if purpose is not None else row[0]
        final_params = params_json if params_json is not None else row[1]
        final_returns = returns_json if returns_json is not None else row[2]

        missing = []
        if final_purpose is None:
            missing.append("purpose")
        if final_params is None:
            missing.append("parameters")
        if final_returns is None:
            missing.append("returns")
        if missing:
            return FinalizeResult(
                success=False,
                error=f"Cannot finalize function '{name}': {', '.join(missing)} not populated. "
                      f"Set at reserve or pass to finalize."
            )

        # Effect: finalize function
        _finalize_function_effect(
            conn,
            function_id,
            name,
            final_purpose,
            final_params,
            final_returns
        )

        # Warn (never refuse) when the name is not defined in the file's source,
        # or the recorded parameters disagree with its signature
        warnings = function_name_warnings(conn, ((file_id, name),), project_root) + \
            function_signature_warnings(conn, ((file_id, name, final_params),), project_root)

        # The description now matches the code: remember the code it describes
        record_source_hashes(conn, ((function_id, file_id, name),), project_root)
        conn.commit()

        conn.close()

        # Effect: update file timestamp (uses separate connection)
        timestamp_result = update_file_timestamp(file_id, project_root=project_root)
        if not timestamp_result.success:
            return FinalizeResult(
                success=False,
                error=f"Finalized but timestamp update failed: {timestamp_result.error}"
            )

        # Statements about a finding ship only with that finding
        code_check = recorded_code_check(project_root, (file_id,), (function_id,))
        return_statements = gate_return_statements(
            get_return_statements("finalize_function"), {'warnings': warnings, 'code_check': code_check})

        return FinalizeResult(
            success=True,
            function_id=function_id,
            file_id=file_id,
            warnings=warnings,
            code_check=code_check,
            return_statements=return_statements
        )

    except Exception as e:
        return FinalizeResult(
            success=False,
            error=f"Database finalization failed: {str(e)}"
        )

    finally:
        # Connection already closed before update_file_timestamp call
        pass


def finalize_functions(
    functions: List[Dict[str, Any]],
    project_root: Optional[str] = None
) -> FinalizeBatchResult:
    """
    Finalize multiple reserved functions.

    Updates database in transaction. Calls update_file_timestamp once per unique file_id.
    All finalizations succeed or all fail (atomic operation).

    Args:
        functions: List of function objects with keys: function_id, name, file_id, purpose, parameters, returns, skip_id_naming
                   skip_id_naming is optional (defaults to False) and controls per-function validation

    Returns:
        FinalizeBatchResult with success status and finalized IDs

    Example:
        >>> functions = [
        ...     {"function_id": 99, "name": "add_id_99", "file_id": 42},
        ...     {"function_id": 100, "name": "reserve_file", "file_id": 42, "skip_id_naming": True}
        ... ]
        >>> result = finalize_functions(functions)
        >>> result.success
        True
        >>> result.finalized_ids
        (99, 100)
    """
    # Validate input
    if not functions:
        return FinalizeBatchResult(
            success=False,
            error="Functions list cannot be empty"
        )

    # Validate all names and prepare finalization data
    finalizations = []
    named_functions = []
    file_ids = set()

    for func in functions:
        function_id = func.get("function_id")
        name = func.get("name", "")
        file_id = func.get("file_id")
        skip_id_naming = func.get("skip_id_naming", False)

        if function_id is None or file_id is None:
            return FinalizeBatchResult(
                success=False,
                error="All functions must have function_id and file_id"
            )

        # Validate name pattern (unless skipped for this item)
        if not skip_id_naming and not validate_function_id_in_name(name, function_id):
            return FinalizeBatchResult(
                success=False,
                error=f"Function name '{name}' must contain '_id_{function_id}' pattern"
            )

        # Pure: serialize parameters and returns
        params_json = serialize_params(func.get("parameters"))
        returns_json = serialize_returns(func.get("returns"))
        purpose = func.get("purpose")

        finalizations.append((function_id, name, purpose, params_json, returns_json))
        named_functions.append((file_id, name))
        file_ids.add(file_id)

    # Effect: open connection and finalize batch
    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        # Validate all file IDs exist
        for file_id in file_ids:
            if not _check_file_exists(conn, file_id):
                return FinalizeBatchResult(
                    success=False,
                    error=f"File with ID {file_id} not found"
                )

        # Validation gate: merge new values with DB values, reject if any still null
        validated_finalizations = []
        for func_id, func_name, func_purpose, func_params, func_returns in finalizations:
            row = conn.execute(
                "SELECT purpose, parameters, returns FROM functions WHERE id = ?",
                (func_id,)
            ).fetchone()
            if row is None:
                return FinalizeBatchResult(
                    success=False,
                    error=f"Function with ID {func_id} not found"
                )

            final_purpose = func_purpose if func_purpose is not None else row[0]
            final_params = func_params if func_params is not None else row[1]
            final_returns = func_returns if func_returns is not None else row[2]

            missing = []
            if final_purpose is None:
                missing.append("purpose")
            if final_params is None:
                missing.append("parameters")
            if final_returns is None:
                missing.append("returns")
            if missing:
                return FinalizeBatchResult(
                    success=False,
                    error=f"Cannot finalize function '{func_name}': {', '.join(missing)} not populated. "
                          f"Set at reserve or pass to finalize."
                )

            validated_finalizations.append((func_id, func_name, final_purpose, final_params, final_returns))

        # Effect: finalize all functions in transaction
        _finalize_functions_batch_effect(conn, validated_finalizations)

        # Warn (never refuse) for names not defined in their file's source,
        # and for recorded parameters that disagree with the signature
        checked = tuple(
            (file_id, func_id, func_name, func_params)
            for (file_id, _), (func_id, func_name, _, func_params, _) in zip(named_functions, validated_finalizations)
        )
        warnings = function_name_warnings(conn, named_functions, project_root) + \
            function_signature_warnings(conn, ((f, n, p) for f, _, n, p in checked), project_root)

        # The descriptions now match the code: remember the code they describe
        record_source_hashes(conn, ((i, f, n) for f, i, n, _ in checked), project_root)
        conn.commit()

        conn.close()

        # Effect: update timestamps for all affected files
        for file_id in file_ids:
            timestamp_result = update_file_timestamp(file_id, project_root=project_root)
            if not timestamp_result.success:
                return FinalizeBatchResult(
                    success=False,
                    error=f"Finalized but timestamp update failed for file {file_id}: {timestamp_result.error}"
                )

        # Statements about a finding ship only with that finding
        code_check = recorded_code_check(project_root, file_ids, tuple(f[0] for f in finalizations))
        return_statements = gate_return_statements(
            get_return_statements("finalize_functions"), {'warnings': warnings, 'code_check': code_check})

        return FinalizeBatchResult(
            success=True,
            finalized_ids=tuple(f[0] for f in finalizations),
            warnings=warnings,
            code_check=code_check,
            return_statements=return_statements
        )

    except Exception as e:
        return FinalizeBatchResult(
            success=False,
            error=f"Batch finalization failed: {str(e)}"
        )

    finally:
        # Connection already closed before update_file_timestamp calls
        pass


def search_functions(
    search_string: str,
    include_details: bool = True,
    details_only: bool = False,
    limit: Optional[int] = DEFAULT_SEARCH_LIMIT,
    project_root: Optional[str] = None
) -> FunctionQueryResult:
    """
    Search functions by name or purpose using FTS5 full-text search.

    The search text is split into words; a function matches when ANY word
    prefix-matches its name or purpose, ranked so functions matching more
    words come first. Punctuation and stopwords are ignored. Falls back to
    per-word LIKE if the FTS5 table is not available (pre-migration databases).

    Args:
        search_string: Free-text search (one or more words)
        include_details: If False, omit purpose/parameters/returns
        details_only: If True, return only id/name + purpose/parameters/returns
        limit: Maximum functions returned, best matches first (default 20; None = all)

    Returns:
        FunctionQueryResult with matching function records; total_count is the match count before limit

    Example:
        >>> result = search_functions("calculate")
        >>> result.success
        True
        >>> [f.name for f in result.functions]
        ['calculate_sum_id_42', 'calculate_total_id_55']
    """
    limit_error = validate_result_limit(limit)
    if limit_error:
        return FunctionQueryResult(success=False, error=limit_error)

    terms = tokenize_search_terms(search_string)
    if not terms:
        return FunctionQueryResult(
            success=True,
            functions=(),
            return_statements=get_return_statements("search_functions"),
        )

    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        try:
            # FTS5 path: relevance-ranked results
            cursor = conn.execute(
                """SELECT f.*, fi.name AS file_name, fi.path AS file_path
                FROM functions f
                JOIN functions_fts ON f.id = functions_fts.rowid
                LEFT JOIN files fi ON f.file_id = fi.id
                WHERE functions_fts MATCH ?
                ORDER BY bm25(functions_fts, 5.0, 1.0)""",
                (build_fts_match_expression(terms),)
            )
        except sqlite3.OperationalError:
            # Fallback: per-term LIKE search (FTS5 table missing)
            like_sql, like_params = build_like_clause(('f.name', 'f.purpose'), terms)
            cursor = conn.execute(
                f"""SELECT f.*, fi.name AS file_name, fi.path AS file_path
                FROM functions f
                LEFT JOIN files fi ON f.file_id = fi.id
                WHERE {like_sql}
                ORDER BY f.name""",
                like_params
            )

        rows, total_count = cap_results(cursor.fetchall(), limit)
        function_records = tuple(
            row_to_function_record(row, include_details=include_details, details_only=details_only)
            for row in rows
        )

        return FunctionQueryResult(
            success=True,
            functions=function_records,
            total_count=total_count,
            return_statements=get_return_statements("search_functions")
        )

    except Exception as e:
        return FunctionQueryResult(
            success=False,
            error=f"Search failed: {str(e)}"
        )

    finally:
        conn.close()


def get_function_by_name(
    function_name: str,
    include_details: bool = True,
    details_only: bool = False,
    file_path: Optional[str] = None,
    file_id: Optional[int] = None,
    project_root: Optional[str] = None
) -> FunctionQueryResult:
    """
    Get functions by name (very high-frequency lookup).

    Queries functions table for exact name match with file data via JOIN.
    Returns all matches since multiple functions can share the same name
    across different files (e.g., main() in multiple __main__.py files);
    file_path or file_id narrows to one file.

    Args:
        function_name: Function name to look up (e.g., 'calculate_sum_id_42' or 'main')
        file_path: Only the function defined in this project-relative file
        file_id: Only the function defined in this tracked file

    Returns:
        FunctionQueryResult with tuple of function records including file_name and file_path

    Example:
        >>> result = get_function_by_name("main")
        >>> result.success
        True
        >>> len(result.functions)
        2
        >>> result.functions[0].file_path
        'src/aimfp/watchdog/__main__.py'
        >>> result.functions[1].file_path
        'src/aimfp/__main__.py'
    """
    # Effect: open connection and query
    project_root = project_root or get_cached_project_root()
    conn = _open_project_connection(project_root)

    try:
        rows = tuple(
            row for row in _get_function_by_name_effect(conn, function_name)
            if (file_id is None or row["file_id"] == file_id)
            and (file_path is None or row["file_path"] == strip_dot_slash(file_path))
        )

        # Pure: convert rows to immutable records
        function_records = tuple(
            row_to_function_record(row, include_details=include_details, details_only=details_only)
            for row in rows
        )
        notes = query_note_refs(conn, 'functions', (f.id for f in function_records))

        return FunctionQueryResult(
            success=True,
            functions=function_records,
            total_count=len(function_records),
            notes=notes,
            return_statements=note_ref_return_statements(get_return_statements("get_function_by_name"), notes)
        )

    except Exception as e:
        return FunctionQueryResult(
            success=False,
            error=f"Query failed: {str(e)}"
        )

    finally:
        conn.close()
