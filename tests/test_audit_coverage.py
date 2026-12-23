"""Audits say what they did not check, and are never clean about it (task 79)."""
import os
import sqlite3

import pytest

from aimfp.database.connection import clear_project_root_cache
from aimfp.helpers.audit.cli import render_text
from aimfp.helpers.audit.gate import audit_work_item, gate_summary
from aimfp.helpers.audit.tracking_audit import audit_tracking
from aimfp.helpers.catalog.reconcile import reconcile_paths
from aimfp.helpers.catalog.register import catalog_files
from aimfp.helpers.orchestrators.entry_points import aimfp_init


@pytest.fixture
def root(tmp_path):
    clear_project_root_cache()
    assert aimfp_init(str(tmp_path), init_git=False).success
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok.py").write_text('def f(x: int) -> int:\n    """Pure: Same."""\n    return x\n')
    (tmp_path / "src" / "a.ts").write_text("export const total = (x: number): number => x\n")
    assert reconcile_paths(["src/ok.py"], project_root=str(tmp_path)).success
    assert catalog_files([{"name": "a.ts", "path": "src/a.ts", "language": "typescript"}],
                         project_root=str(tmp_path)).success
    yield str(tmp_path)
    clear_project_root_cache()


def _audit(root, *paths):
    return audit_tracking(paths=list(paths), include=["functions", "interactions"], project_root=root)


def test_a_file_that_cannot_be_checked_is_never_clean(root):
    r = _audit(root, "src/a.ts")
    assert not r.blocking and not r.warnings
    assert r.clean is False
    (gap,) = r.scope["not_checked"]
    assert (gap["language"], gap["files"]) == ("typescript", 1)
    assert "names only" in gap["checked"]
    assert any("not_checked" in s for s in r.return_statements)
    assert "not checked: 1 typescript" in render_text(r)


def test_a_fully_checked_scope_stays_clean_and_quiet(root):
    r = _audit(root, "src/ok.py")
    assert r.clean is True and "not_checked" not in r.scope
    assert not any("not_checked" in s for s in r.return_statements)


def test_files_of_one_language_share_an_entry_and_say_how_many(root):
    with open(os.path.join(root, "src", "b.ts"), "w") as f:
        f.write("export const b = 1\n")
    catalog_files([{"name": "b.ts", "path": "src/b.ts", "language": "typescript"}], project_root=root)
    (gap,) = _audit(root, "src/a.ts", "src/b.ts", "src/ok.py").scope["not_checked"]
    assert gap["files"] == 2


def test_an_unparseable_python_file_says_why(root):
    with open(os.path.join(root, "src", "ok.py"), "w") as f:
        f.write("def f(:\n")
    (gap,) = _audit(root, "src/ok.py").scope["not_checked"]
    assert gap["checked"] == "nothing" and "SyntaxError" in gap["reason"]


def test_completing_a_task_mentions_files_the_gate_could_not_read(root):
    conn = sqlite3.connect(os.path.join(root, ".aimfp-project", "project.db"))
    file_id = conn.execute("SELECT id FROM files WHERE path = 'src/a.ts'").fetchone()[0]
    conn.execute("INSERT INTO task_files (reference_table, reference_id, file_id) VALUES ('tasks', 1, ?)", (file_id,))
    conn.execute("INSERT INTO completion_path (id, name, order_index) VALUES (1, 'p', 1)")
    conn.execute("INSERT INTO milestones (id, completion_path_id, name) VALUES (1, 1, 'm')")
    conn.execute("INSERT INTO tasks (id, milestone_id, name) VALUES (1, 1, 't')")
    conn.commit()
    conn.close()
    verdict = audit_work_item(root, "tasks", 1)
    assert not verdict.blocked
    summary = gate_summary(verdict)
    assert summary["not_checked"][0]["language"] == "typescript"
