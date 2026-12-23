"""
AIMFP Helper Functions - Language Reader Format

What a language reader says about a project's code, in one format that names
nothing specific to a language or to AIMFP's database. A reader is a command
the project supplies (see reader_config.py); this module parses and validates
what it prints and turns it into the records Python extraction also gives, so
every check works on both.

Format 1 is one JSON object on stdout, always for the whole project:

    {"format": 1, "language": "typescript", "provides": [...]?, "files": [
      {"path": "src/a.ts", "error": null,
       "declarations": [{"name", "line", "kind": "function" | "wrapped" | "value",
         "exported", "nested",
         "parameters": [{"name": str | null, "fields": [str], "type", "required"}],
         "returns": str | null, "description", "bodyHash",
         "uses":  [{"path", "name", "how": "call" | "borrow"}],
         "types": [{"path", "name", "where": ["parameters" | "returns" | "body"]}]}],
       "types": [{"name", "line", "exported", "description", "definition": {}}]}]}

- Paths are relative to the project root, with '/'.
- declarations holds every declaration, private ones too (exported false):
  links are followed through them. What a nested declaration uses is listed on
  the function around it as well.
- wrapped is a function inside a call (memo(...), handler(...)): it exists but
  has no signature of its own, so its parameters are never compared.
- A parameter with a null name is taken apart in place ({ a, b }); fields says
  what it takes.
- uses and types name the file that DEFINES the target, re-exports followed.
- error is set when a file could not be read: nothing is concluded about it.
- provides (optional) lists what the reader supplies, out of PROVIDABLE; left
  out, it supplies everything. A check whose input is not supplied is skipped
  and reported as not checked.
"""

import json
from dataclasses import dataclass
from typing import Any, Dict, Final, FrozenSet, Optional, Tuple

from .extract import ExtractedEntities, ExtractedFunction, ExtractedType


READER_FORMAT: Final[int] = 1
PROVIDABLE: Final[FrozenSet[str]] = frozenset({'parameters', 'types', 'type_links', 'uses', 'hashes'})
_KINDS: Final[FrozenSet[str]] = frozenset({'function', 'wrapped', 'value'})


# ============================================================================
# Immutable Records
# ============================================================================

@dataclass(frozen=True)
class ReadUse:
    """A name a declaration uses, at the file that defines it. how: 'call' or 'borrow'."""
    path: str
    name: str
    how: str


@dataclass(frozen=True)
class ReadTypeUse:
    """A type a declaration names, and where: 'parameters', 'returns', 'body'."""
    path: str
    name: str
    where: FrozenSet[str]


@dataclass(frozen=True)
class ReadDeclaration:
    """One declaration with everything it uses."""
    function: ExtractedFunction
    kind: str
    uses: Tuple[ReadUse, ...] = ()
    types: Tuple[ReadTypeUse, ...] = ()


@dataclass(frozen=True)
class ReadFile:
    """One file as its reader describes it. error set: nothing may be concluded."""
    path: str
    error: Optional[str] = None
    declarations: Tuple[ReadDeclaration, ...] = ()
    types: Tuple[ExtractedType, ...] = ()
    provides: FrozenSet[str] = PROVIDABLE


# ============================================================================
# Pure Helpers
# ============================================================================

def is_project_path(path: Any) -> bool:
    """Pure: Whether a value is a project-relative path in the form AIMFP records."""
    return (isinstance(path, str) and bool(path) and not path.startswith('/') and '\\' not in path
            and not any(part in ('', '.', '..') for part in path.split('/')))


def read_parameter_record(raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pure: One reader parameter as a parameter record {name, type, required}.
    A parameter taken apart in place gets the name '{ a, b }' plus its fields.
    """
    fields = [str(f) for f in raw.get('fields') or ()]
    name = raw.get('name')
    return {
        'name': name if name else '{ ' + ', '.join(fields) + ' }',
        'type': raw.get('type'),
        'required': bool(raw['required']),
        **({} if name else {'fields': fields}),
    }


def _description(text: Any) -> Optional[str]:
    """Pure: A description on one line, None when there is none."""
    return ' '.join(str(text or '').split()) or None


def _declaration(raw: Dict[str, Any], provides: FrozenSet[str]) -> ReadDeclaration:
    """Pure: One declaration of the format (KeyError / TypeError / ValueError when malformed)."""
    kind = raw['kind']
    if kind not in _KINDS:
        raise ValueError(f"unknown declaration kind '{kind}'")
    signature_known = kind == 'function' and 'parameters' in provides
    returns = raw.get('returns') if 'parameters' in provides else None
    return ReadDeclaration(
        kind=kind,
        function=ExtractedFunction(
            name=str(raw['name']),
            line=int(raw['line']),
            purpose=_description(raw.get('description')),
            parameters=tuple(read_parameter_record(p) for p in raw['parameters'])
            if 'parameters' in provides else (),
            returns={'type': returns} if returns else None,
            is_private=not raw['exported'],
            is_nested=bool(raw['nested']),
            body_hash=(raw['bodyHash'] or None) if 'hashes' in provides else None,
            signature='flexible' if signature_known else 'unknown',
        ),
        uses=tuple(ReadUse(u['path'], u['name'], 'borrow' if u.get('how') == 'borrow' else 'call')
                   for u in raw['uses']) if 'uses' in provides else (),
        types=tuple(ReadTypeUse(t['path'], t['name'], frozenset(t['where'])) for t in raw['types'])
        if 'type_links' in provides else (),
    )


def _type(raw: Dict[str, Any]) -> ExtractedType:
    """Pure: One type of the format."""
    if not isinstance(raw['definition'], dict):
        raise TypeError(f"definition of type '{raw['name']}' is not an object")
    return ExtractedType(
        name=str(raw['name']), line=int(raw['line']), kind='type', definition=raw['definition'],
        description=_description(raw.get('description')), is_private=not raw['exported'],
    )


def _file(raw: Dict[str, Any], provides: FrozenSet[str]) -> ReadFile:
    """Pure: One file of the format."""
    if not is_project_path(raw['path']):
        raise ValueError(f"'{raw['path']}' is not a path relative to the project root")
    if raw.get('error'):
        return ReadFile(path=raw['path'], error=str(raw['error']), provides=provides)
    return ReadFile(
        path=raw['path'],
        declarations=tuple(_declaration(d, provides) for d in raw['declarations']),
        types=tuple(_type(t) for t in raw['types']) if 'types' in provides else (),
        provides=provides,
    )


def parse_reader_output(text: str) -> Tuple[Dict[str, ReadFile], Optional[str]]:
    """
    Pure: What a reader printed, by path.

    Anything malformed refuses the whole output: half an answer would make
    the missing half look like code that is gone.

    Returns:
        (path -> ReadFile, None) or ({}, why the output cannot be used)
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        return ({}, f"its output is not JSON ({exc})")
    if not isinstance(data, dict) or not isinstance(data.get('files'), list):
        return ({}, "its output is not an object with a files list")
    if data.get('format') != READER_FORMAT:
        return ({}, f"it writes format {data.get('format')!r}; this AIMFP reads format {READER_FORMAT}")
    declared = data.get('provides')
    if declared is not None and not isinstance(declared, list):
        return ({}, "provides is not a list")
    provides = PROVIDABLE if declared is None else frozenset(map(str, declared)) & PROVIDABLE
    files: Dict[str, ReadFile] = {}
    for position, raw in enumerate(data['files']):
        try:
            found = _file(raw, provides)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            where = raw.get('path') if isinstance(raw, dict) else None
            detail = f"{exc} is missing" if isinstance(exc, KeyError) else str(exc)
            return ({}, f"file {where or position} does not follow the format: {detail}")
        files[found.path] = found
    return (files, None)


def entities_from_read_file(read: ReadFile) -> ExtractedEntities:
    """
    Pure: A read file as extracted entities, so checks need not know where they
    came from. Functions are the 'function' and 'wrapped' declarations; every
    other declared name goes to other_names, since a tracked name may be a
    value (a schema, a table) and still exist.
    """
    if read.error is not None:
        return ExtractedEntities(fidelity='none', parse_error=read.error)
    functions = tuple(d.function for d in read.declarations if d.kind != 'value')
    top_level = {f.name for f in functions if not f.is_nested}
    return ExtractedEntities(
        functions=functions,
        types=read.types,
        fidelity='full',
        other_names=frozenset(d.function.name for d in read.declarations) - top_level,
    )


def unprovided_checks(read: ReadFile) -> Tuple[str, ...]:
    """Pure: What this file's reader does not supply, sorted (empty when it supplies everything)."""
    return tuple(sorted(PROVIDABLE - read.provides))


def declaration_named(read: ReadFile, name: str) -> Optional[ReadDeclaration]:
    """Pure: The declaration a tracked name stands for: a top-level one before a nested one."""
    named = tuple(d for d in read.declarations if d.function.name == name)
    return next((d for d in named if not d.function.is_nested), named[0] if named else None)

