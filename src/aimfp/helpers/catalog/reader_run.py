"""
AIMFP Helper Functions - Running Language Readers

The one door between AIMFP and project-supplied readers: which files a reader
covers, running it, and the entities of a file whoever read it.

A reader always describes the whole project, so its result is kept in memory
and reused until a source file changes. Whatever goes wrong (no reader, not
approved, not found, failing, hanging, invalid output, file left out) comes
back as a reason per file: those files fall back to names only and are
reported as not checked. Nothing is ever concluded from a reader that failed.
"""

import functools
import os
import signal
import subprocess
from dataclasses import dataclass, field
from typing import Dict, Final, Iterable, Optional, Tuple

from ...watchdog.config import EXCLUDED_DIRS, detect_language
from .extract import ExtractedEntities, extract_entities
from .reader_config import (
    BUILT_IN_LANGUAGES, LanguageReader, _effect_is_approved, _effect_language_readers, reader_for_path,
)
from .reader_format import ReadFile, entities_from_read_file, parse_reader_output


READER_TIMEOUT_SECONDS: Final[int] = 60
_ERROR_TAIL: Final[int] = 300
APPROVE_HINT: Final[str] = "a person must approve it: run `aimfp readers approve` in the project folder, in a terminal"


# ============================================================================
# Immutable Records
# ============================================================================

@dataclass(frozen=True)
class LanguageReads:
    """
    What the readers said for a set of wanted files.

    files: every file the readers that ran described, by path (more than was
        wanted: a reader describes the whole project)
    problems: wanted path -> why no reader's answer is available for it
    """
    files: Dict[str, ReadFile] = field(default_factory=dict)
    problems: Dict[str, str] = field(default_factory=dict)


# ============================================================================
# Pure Helpers
# ============================================================================

def entities_of(path: str, source: str, reads: LanguageReads) -> ExtractedEntities:
    """Pure: A file's entities: its reader's answer when there is one, else AIMFP's own extraction."""
    read = reads.files.get(path)
    return entities_from_read_file(read) if read is not None else extract_entities(source, detect_language(path))


def needs_reader(path: str) -> bool:
    """Pure: Whether a file is in a language AIMFP tracks but does not read in full itself."""
    language = detect_language(path)
    return language is not None and language not in BUILT_IN_LANGUAGES


# ============================================================================
# Effects
# ============================================================================

def _effect_stop_group(process: subprocess.Popen) -> None:
    """Effect: End a reader and everything it started (a wrapper such as pnpm leaves children behind)."""
    try:
        if os.name == 'posix':
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass


def _effect_run_command(project_root: str, command: Tuple[str, ...],
                        timeout: float = READER_TIMEOUT_SECONDS) -> Tuple[str, Optional[str]]:
    """
    Effect: Run a reader from the project root, without a shell and with no input.

    Returns:
        (what it printed, None) or ('', why it cannot be used)
    """
    try:
        process = subprocess.Popen(
            command, cwd=project_root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, start_new_session=True)
    except (OSError, ValueError) as exc:
        return ('', f"it could not be started ({exc})")
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _effect_stop_group(process)
        process.communicate()
        return ('', f"it did not finish within {timeout:g} seconds")
    if process.returncode != 0:
        said = err.decode('utf-8', 'replace').strip()[-_ERROR_TAIL:]
        return ('', f"it failed with exit code {process.returncode}" + (f": {said}" if said else ''))
    try:
        return (out.decode('utf-8'), None)
    except UnicodeDecodeError:
        return ('', "its output is not UTF-8")


def _effect_source_stamp(project_root: str) -> Tuple[Tuple[str, int, int], ...]:
    """
    Effect: (path, modification time, size) of every source and JSON file, which
    a reader's answer depends on. JSON counts because project configuration
    (tsconfig.json, package.json) changes how names resolve.
    """
    def entries() -> Iterable[Tuple[str, int, int]]:
        for folder, folders, names in os.walk(project_root):
            folders[:] = sorted(f for f in folders if f not in EXCLUDED_DIRS)
            for name in sorted(names):
                if detect_language(name) is not None or name.endswith('.json'):
                    path = os.path.join(folder, name)
                    try:
                        stat = os.stat(path)
                    except OSError:
                        continue
                    yield (path, stat.st_mtime_ns, stat.st_size)
    return tuple(entries())


@functools.lru_cache(maxsize=4)
def _effect_read_cached(project_root: str, command: Tuple[str, ...],
                        stamp: Tuple[Tuple[str, int, int], ...]) -> Dict[str, ReadFile]:
    """Effect: A reader's files. Raises RuntimeError on any failure, so a failure is never remembered."""
    text, problem = _effect_run_command(project_root, command)
    files, invalid = ({}, problem) if problem else parse_reader_output(text)
    if invalid:
        raise RuntimeError(invalid)
    return files


def _effect_run_reader(project_root: str, reader: LanguageReader) -> Tuple[Dict[str, ReadFile], Optional[str]]:
    """
    Effect: What an approved reader says, run again only after a source file
    changed. Files outside the reader's own extensions are dropped.

    Returns:
        (path -> ReadFile, None) or ({}, why there is no answer)
    """
    if not _effect_is_approved(project_root, reader):
        return ({}, f"its reader is not approved; {APPROVE_HINT}")
    try:
        files = _effect_read_cached(project_root, reader.command, _effect_source_stamp(project_root))
    except RuntimeError as exc:
        return ({}, f"its reader gave no answer: {exc}")
    return ({p: f for p, f in files.items() if reader_for_path((reader,), p) is not None}, None)


def _effect_read_languages(project_root: str, paths: Iterable[str]) -> LanguageReads:
    """
    Effect: Run the readers the given files need.

    Args:
        project_root: Absolute project root
        paths: Project-relative paths about to be checked; files AIMFP reads
            itself, and languages it does not track, are ignored
    """
    wanted = tuple(dict.fromkeys(p for p in paths if needs_reader(p)))
    if not wanted:
        return LanguageReads()
    readers, invalid = _effect_language_readers(project_root)
    covering = {path: reader_for_path(readers, path) for path in wanted}
    answers = {
        reader: _effect_run_reader(project_root, reader)
        for reader in dict.fromkeys(r for r in covering.values() if r is not None)
    }

    def problem(path: str) -> Optional[str]:
        reader = covering[path]
        if reader is None:
            return '; '.join(invalid) or f"no reader is set up for {detect_language(path)}"
        files, failed = answers[reader]
        return failed or (None if path in files else "its reader did not describe this file")

    return LanguageReads(
        files={p: f for files, _ in answers.values() for p, f in files.items()},
        problems={path: why for path in wanted for why in (problem(path),) if why},
    )
