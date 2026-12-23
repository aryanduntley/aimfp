"""
AIMFP Helper Functions - `aimfp readers` Command Line

Where a person allows a project's language readers to run on their computer:

    aimfp readers list
    aimfp readers approve
    aimfp readers revoke
    (each accepts --project-dir REL)

The commands come from the project's settings, so a project someone else wrote
could name anything. approve shows each command exactly as it is stored and
asks the person to type 'approve'. It refuses unless stdin is an interactive
terminal, so an AI's shell tool, whose stdin is a pipe, cannot approve through
it. There is deliberately no flag to skip that.

Exit codes: 0 done, 1 refused or declined, 2 usage or runtime error.
"""

import argparse
import os
import sys
from typing import Callable, Final, Optional, Sequence

from ...database.connection import _discover_project_root, set_project_dir_override
from .reader_config import (
    READERS_SETTING, LanguageReader, _effect_approve_reader, _effect_is_approved, _effect_language_readers,
    _effect_revoke_readers, command_text,
)
from .reader_run import _effect_run_reader


EXIT_DONE: Final[int] = 0
EXIT_REFUSED: Final[int] = 1
EXIT_ERROR: Final[int] = 2
_CONFIRM: Final[str] = 'approve'


# ============================================================================
# Pure Helpers
# ============================================================================

def build_readers_parser() -> argparse.ArgumentParser:
    """Pure: The argument parser for `aimfp readers`."""
    parser = argparse.ArgumentParser(
        prog='aimfp readers',
        description="List, approve or revoke the commands this project uses to read other languages. "
                    "Approval is a person's decision; run it yourself in a terminal.",
    )
    parser.add_argument('--project-dir', help='project folder relative to the working directory (default .aimfp-project)')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='show each reader and whether it may run here')
    commands.add_parser('approve', help='allow the readers as they are now (interactive)')
    commands.add_parser('revoke', help='forbid every reader of this project on this computer')
    return parser


def render_reader(reader: LanguageReader, approved: bool) -> str:
    """Pure: One reader as a person is shown it."""
    return (f"{', '.join(reader.extensions)}  [{'approved' if approved else 'not approved'}]\n"
            f"    runs {command_text(reader)}")


# ============================================================================
# Effects
# ============================================================================

def _effect_approve_one(
    project_root: str,
    reader: LanguageReader,
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> bool:
    """Effect: Show one reader, ask, and on approval record it and try it once."""
    say(render_reader(reader, False))
    say(f"    in {os.path.realpath(project_root)}\n"
        "    It runs with your permissions during audits and tracking. The approval covers this exact command;\n"
        "    later changes to the scripts it starts run without asking again. Approve it only if you trust this project.")
    if ask(f"Type '{_CONFIRM}' to allow it, anything else to skip: ").strip() != _CONFIRM:
        say('not approved')
        return False
    _effect_approve_reader(project_root, reader)
    files, problem = _effect_run_reader(project_root, reader)
    say(f"approved, but {problem}" if problem else f"approved; it described {len(files)} file(s)")
    return True


def run_readers_command(
    command: str,
    project_root: str,
    is_tty: bool,
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> int:
    """
    Effect: Run one `aimfp readers` command against a project.

    is_tty, ask and say are passed in so the interactive gate is testable.
    """
    if command == 'revoke':
        count = _effect_revoke_readers(project_root)
        say(f"{count} approval(s) withdrawn" if count else 'nothing was approved for this project')
        return EXIT_DONE

    readers, problems = _effect_language_readers(project_root)
    for problem in problems:
        say(f"not usable: {problem}")
    if not readers:
        say(f"no language readers are set up (user setting {READERS_SETTING})")
        return EXIT_ERROR if problems else EXIT_DONE
    approved = {reader: _effect_is_approved(project_root, reader) for reader in readers}

    if command == 'list':
        say('\n'.join(render_reader(reader, approved[reader]) for reader in readers))
        return EXIT_DONE

    waiting = tuple(reader for reader in readers if not approved[reader])
    if not waiting:
        say('every reader is already approved')
        return EXIT_DONE
    if not is_tty:
        say("approve needs an interactive terminal: approval is a person's decision, "
            "so it cannot be piped or scripted. Run this command yourself.")
        return EXIT_REFUSED
    answers = tuple(_effect_approve_one(project_root, reader, ask, say) for reader in waiting)
    return EXIT_DONE if all(answers) else EXIT_REFUSED


def main_readers(argv: Sequence[str], cwd: Optional[str] = None) -> int:
    """
    Effect: Entry point for `aimfp readers`; returns the exit code.

    Args:
        argv: Arguments after 'readers'
        cwd: Working directory to discover the project from (default: the process cwd)
    """
    try:
        args = build_readers_parser().parse_args(list(argv))
    except SystemExit as exc:
        return EXIT_DONE if exc.code == 0 else EXIT_ERROR
    workdir = cwd or os.getcwd()
    try:
        if args.project_dir:
            set_project_dir_override(workdir, args.project_dir)
        project_root = _discover_project_root() if cwd is None else (
            workdir if os.path.isdir(os.path.join(workdir, args.project_dir or '.aimfp-project')) else None)
        if project_root is None:
            print("no AIMFP project found from the working directory "
                  "(run aimfp_init, or pass --project-dir)", file=sys.stderr)
            return EXIT_ERROR
        return run_readers_command(args.command, project_root, sys.stdin.isatty(), input, print)
    except Exception as exc:
        print(f"readers failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
