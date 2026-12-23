"""
AIMFP Helper Functions - Language Reader Setting and Approval

Which command reads which files, and whether a person allowed it to run.

The user setting language_readers is a JSON list, one entry per language:

    [{"extensions": [".ts", ".tsx"], "command": ["node", "scripts/aimfp/read.ts"]}]

The command is a list (never a shell string), runs from the project root, and
prints the reader format (reader_format.py).

The setting is stored with the project, so opening someone else's project must
never run its command. A reader runs only after a person approved that exact
entry for that exact folder with `aimfp readers approve` (reader_cli.py).
Approvals live in the user's own configuration folder, never in the project,
so a project cannot bring its own approval along. Changing the command or the
extensions voids the approval.
"""

import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Final, List, Optional, Tuple

from ...database.connection import _close_connection, _open_connection, get_user_preferences_db_path
from ...watchdog.config import EXTENSION_LANGUAGES


READERS_SETTING: Final[str] = 'language_readers'
APPROVALS_FILE: Final[str] = 'approved_readers.json'
BUILT_IN_LANGUAGES: Final[Tuple[str, ...]] = ('python',)


# ============================================================================
# Immutable Records
# ============================================================================

@dataclass(frozen=True)
class LanguageReader:
    """One configured reader: the file extensions it covers and its command."""
    extensions: Tuple[str, ...]
    command: Tuple[str, ...]


# ============================================================================
# Pure Helpers
# ============================================================================

def _reader_problem(entry: Any) -> Optional[str]:
    """Pure: Why a language_readers entry cannot be used, or None."""
    if not isinstance(entry, dict):
        return "is not an object with extensions and command"
    extensions, command = entry.get('extensions'), entry.get('command')
    if not (isinstance(command, list) and command and all(isinstance(c, str) and c for c in command)):
        return 'needs command as a list of strings, e.g. ["node", "scripts/read.ts"]'
    if not (isinstance(extensions, list) and extensions and all(isinstance(e, str) for e in extensions)):
        return 'needs extensions as a list, e.g. [".ts", ".tsx"]'
    unknown = tuple(e for e in extensions if e.lower() not in EXTENSION_LANGUAGES)
    if unknown:
        return f"names extensions AIMFP does not track: {', '.join(unknown)}"
    built_in = tuple(e for e in extensions if EXTENSION_LANGUAGES[e.lower()] in BUILT_IN_LANGUAGES)
    if built_in:
        return f"names {', '.join(built_in)}, which AIMFP reads itself"
    return None


def parse_language_readers(raw: Optional[str]) -> Tuple[Tuple[LanguageReader, ...], Tuple[str, ...]]:
    """
    Pure: The setting's usable readers and what is wrong with the others.

    Args:
        raw: Stored setting text (None or empty: no readers)

    Returns:
        (readers, problems); an extension belongs to the first reader naming it
    """
    if not (raw or '').strip():
        return ((), ())
    try:
        entries = json.loads(raw)
    except ValueError as exc:
        return ((), (f"{READERS_SETTING} is not JSON ({exc})",))
    if not isinstance(entries, list):
        return ((), (f"{READERS_SETTING} is not a list",))
    readers: List[LanguageReader] = []
    problems: List[str] = []
    for number, entry in enumerate(entries, start=1):
        problem = _reader_problem(entry)
        if problem:
            problems.append(f"{READERS_SETTING} entry {number} {problem}")
            continue
        taken = {e for reader in readers for e in reader.extensions}
        extensions = tuple(dict.fromkeys(e.lower() for e in entry['extensions'] if e.lower() not in taken))
        if extensions:
            readers.append(LanguageReader(extensions=extensions, command=tuple(entry['command'])))
    return (tuple(readers), tuple(problems))


def reader_for_path(readers: Tuple[LanguageReader, ...], path: str) -> Optional[LanguageReader]:
    """Pure: The reader covering a file, by extension."""
    extension = os.path.splitext(path)[1].lower()
    return next((reader for reader in readers if extension in reader.extensions), None)


def command_text(reader: LanguageReader) -> str:
    """Pure: The command as it is stored, with every unusual character escaped so nothing hides in it."""
    return json.dumps(list(reader.command))


def reader_fingerprint(reader: LanguageReader) -> str:
    """Pure: The hash an approval is bound to: the exact command and the extensions."""
    content = json.dumps([list(reader.command), sorted(reader.extensions)])
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def approval_in(approvals: Tuple[Dict[str, Any], ...], root: str, reader: LanguageReader) -> Optional[Dict[str, Any]]:
    """Pure: The approval of this exact reader for this exact folder, or None."""
    fingerprint = reader_fingerprint(reader)
    return next((a for a in approvals if a.get('root') == root and a.get('fingerprint') == fingerprint), None)


# ============================================================================
# Effects
# ============================================================================

def _effect_language_readers(project_root: str) -> Tuple[Tuple[LanguageReader, ...], Tuple[str, ...]]:
    """Effect: parse_language_readers of the project's setting (none when it has no preferences database)."""
    path = get_user_preferences_db_path(project_root)
    if not os.path.exists(path):
        return ((), ())
    conn = _open_connection(path, readonly=True)
    try:
        row = conn.execute(
            "SELECT setting_value FROM user_settings WHERE setting_key = ?", (READERS_SETTING,)).fetchone()
        return parse_language_readers(row[0] if row else None)
    finally:
        _close_connection(conn)


def _effect_approvals_path() -> str:
    """Effect: Where approvals are kept: the user's configuration folder, outside every project."""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'aimfp', APPROVALS_FILE)


def _effect_approvals() -> Tuple[Dict[str, Any], ...]:
    """Effect: Every recorded approval (none when the file is absent or unreadable)."""
    try:
        with open(_effect_approvals_path(), encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ()
    found = data.get('approvals') if isinstance(data, dict) else None
    return tuple(a for a in found if isinstance(a, dict)) if isinstance(found, list) else ()


def _effect_write_approvals(approvals: Tuple[Dict[str, Any], ...]) -> None:
    """Effect: Replace the approvals file in one step, readable by its owner only."""
    path = _effect_approvals_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(handle, 'w', encoding='utf-8') as f:
        json.dump({'approvals': list(approvals)}, f, indent=2)
    os.replace(temporary, path)


def _effect_is_approved(project_root: str, reader: LanguageReader) -> bool:
    """Effect: Whether a person approved this exact reader for this folder."""
    return approval_in(_effect_approvals(), os.path.realpath(project_root), reader) is not None


def _effect_approve_reader(project_root: str, reader: LanguageReader) -> None:
    """Effect: Record a person's approval. Only the interactive command line may call this."""
    root = os.path.realpath(project_root)
    others = tuple(a for a in _effect_approvals()
                   if (a.get('root'), a.get('fingerprint')) != (root, reader_fingerprint(reader)))
    _effect_write_approvals(others + ({
        'root': root,
        'fingerprint': reader_fingerprint(reader),
        'command': list(reader.command),
        'extensions': list(reader.extensions),
        'approved_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
    },))


def _effect_revoke_readers(project_root: str) -> int:
    """Effect: Withdraw every approval of this folder; returns how many there were."""
    root = os.path.realpath(project_root)
    approvals = _effect_approvals()
    kept = tuple(a for a in approvals if a.get('root') != root)
    if len(kept) != len(approvals):
        _effect_write_approvals(kept)
    return len(approvals) - len(kept)
