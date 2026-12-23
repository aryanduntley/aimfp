"""The watchdog covers what an edit leaves behind, and says it between checkpoints (task 82)."""
import json
import os
import sqlite3
import sys
import time

import pytest

from aimfp.database.connection import clear_project_root_cache
from aimfp.helpers.catalog.reader_config import _effect_approve_reader, _effect_language_readers
from aimfp.helpers.catalog.reconcile import reconcile_paths
from aimfp.helpers.orchestrators.entry_points import aimfp_init
from aimfp.mcp_server import server
from aimfp.watchdog import drift
from aimfp.watchdog.config import get_reminders_path
from aimfp.watchdog.drift import FileDrift, _effect_drift_notice, _effect_files_drift, build_audit_drift_reminders
from aimfp.watchdog.reminders import _effect_read_reminders
from aimfp.watchdog.watcher import _effect_process_file_event, _effect_quiet_batch
from aimfp.wrappers.filesystem_observer import EVENT_MODIFIED, FileEvent

APP = '''from dataclasses import dataclass

@dataclass(frozen=True)
class Order:
    """An order."""
    amount: int

def price(order: Order) -> int:
    """Pure: Price of an order."""
    return order.amount

def total(order: Order) -> int:
    """Pure: Price with tax."""
    return price(order) + 1
'''
CHANGED = APP.replace("price(order) + 1", "price(order) + 2")


@pytest.fixture(autouse=True)
def own_config_folder(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))
    monkeypatch.setattr(server, "_announced_drift", frozenset())


@pytest.fixture
def root(tmp_path, monkeypatch):
    clear_project_root_cache()
    assert aimfp_init(str(tmp_path), init_git=False).success
    root = str(tmp_path)
    write(root, "src/app.py", APP)
    assert reconcile_paths(["src/app.py"], project_root=root).success
    sql(root, "INSERT INTO types_functions (type_id, function_id, role) SELECT t.id, f.id, 'accessor' FROM types t, functions f")
    os.makedirs(os.path.dirname(get_reminders_path(root)), exist_ok=True)
    yield root
    clear_project_root_cache()


def write(root, path, text):
    os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
    with open(os.path.join(root, path), "w") as f:
        f.write(text)


def sql(root, text, *args):
    conn = sqlite3.connect(os.path.join(root, ".aimfp-project", "project.db"))
    try:
        rows = conn.execute(text, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def save(root, path, text, **kwargs):
    """Write a file and let the watchdog see it; returns that file's drift message (or None)."""
    write(root, path, text)
    event = FileEvent(event_type=EVENT_MODIFIED, src_path=os.path.join(root, path), is_directory=False,
                      timestamp=time.time())
    db = os.path.join(root, ".aimfp-project", "project.db")
    _effect_process_file_event(event, root, root, db, get_reminders_path(root), None, {}, **kwargs)
    return message(root, path)


def message(root, path):
    found = [r["message"] for r in _effect_read_reminders(get_reminders_path(root))
             if r["type"] == "audit_drift" and r["file"] == path]
    assert len(found) <= 1
    return found[0] if found else None


def test_correct_tracking_leaves_no_reminder(root):
    assert save(root, "src/app.py", APP + "\n# a comment\n") is None


def test_a_changed_body_names_the_function_whose_description_may_be_wrong(root):
    said = save(root, "src/app.py", CHANGED)
    assert "code changed since described: total." in said and "price" not in said


def test_a_missing_type_link_is_reported(root):
    sql(root, "DELETE FROM types_functions WHERE function_id = (SELECT id FROM functions WHERE name = 'price')")
    assert "missing_type_links=1" in save(root, "src/app.py", APP)


def test_an_edge_the_code_dropped_is_reported_for_its_caller(root):
    assert "stale_interactions=1" in save(root, "src/app.py", APP.replace("price(order) + 1", "1"))


def test_a_half_edited_file_keeps_its_reminder(root):
    said = save(root, "src/app.py", CHANGED)
    assert save(root, "src/app.py", CHANGED + "def broken(:\n") == said


def test_several_files_are_checked_in_one_audit(root, monkeypatch):
    write(root, "src/two.py", 'def two() -> int:\n    """Pure: Two."""\n    return 2\n')
    assert reconcile_paths(["src/two.py"], project_root=root).success
    write(root, "src/two.py", 'def two() -> int:\n    """Pure: Two."""\n    return 3\n')
    write(root, "src/app.py", CHANGED)
    found = _effect_files_drift(root, ["src/app.py", "src/two.py"])
    assert (found["src/app.py"].changed, found["src/two.py"].changed) == (("total",), ("two",))


def test_long_lists_of_changed_functions_are_cut():
    (reminder,) = build_audit_drift_reminders("a.py", FileDrift(changed=tuple("abcdefg")))
    assert "a, b, c, d, e and 2 more" in reminder["message"]


# -- between checkpoints ----------------------------------------------------------

LATER = drift.SETTLE_SECONDS + 5


def test_drift_is_announced_once_after_it_settled(root):
    save(root, "src/app.py", CHANGED)
    now = time.time()
    assert _effect_drift_notice(root, frozenset(), now) == (None, frozenset())      # just being recorded
    text, announced = _effect_drift_notice(root, frozenset(), now + LATER)
    assert "src/app.py" in text and "total" in text
    assert _effect_drift_notice(root, announced, now + 2 * LATER) == (None, announced)


def test_drift_recorded_in_the_meantime_is_not_announced(root):
    save(root, "src/app.py", CHANGED)
    write(root, "src/app.py", APP)
    assert _effect_drift_notice(root, frozenset(), time.time() + LATER) == (None, frozenset())
    assert message(root, "src/app.py") is None


def test_new_drift_in_a_file_that_was_clean_again_is_announced(root):
    save(root, "src/app.py", CHANGED)
    announced = _effect_drift_notice(root, frozenset(), time.time() + LATER)[1]
    save(root, "src/app.py", APP)
    announced = _effect_drift_notice(root, announced, time.time())[1]
    assert announced == frozenset()
    save(root, "src/app.py", CHANGED)
    assert _effect_drift_notice(root, announced, time.time() + LATER)[0]


def call(name, **arguments):
    return server.handle_call_tool(1, {"name": name, "arguments": arguments})["result"]["content"]


def test_the_notice_is_a_separate_block_of_the_next_tool_result(root, monkeypatch):
    save(root, "src/app.py", CHANGED)
    monkeypatch.setattr(drift, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(drift, "reminder_age", lambda *_: LATER)
    first = call("get_all_themes")
    assert json.loads(first[0]["text"])["success"] is True
    assert len(first) == 2 and first[1]["text"].startswith("WATCHDOG")
    assert len(call("get_all_themes")) == 1


def test_a_checkpoint_counts_as_having_said_it(root, monkeypatch):
    save(root, "src/app.py", CHANGED)
    monkeypatch.setattr(drift, "reminder_age", lambda *_: LATER)
    assert len(call("aimfp_run", is_new_session=False)) == 1
    assert len(call("get_all_themes")) == 1


def test_a_failing_notice_never_touches_the_result(root, monkeypatch):
    def broken(*_args):
        raise RuntimeError("boom")
    monkeypatch.setattr(drift, "_effect_drift_notice", broken)
    assert len(call("get_all_themes")) == 1


# -- other languages --------------------------------------------------------------

def ts_output(hash):
    return json.dumps({"format": 1, "language": "typescript", "files": [{
        "path": "src/a.ts", "error": None, "types": [], "declarations": [{
            "name": "sum", "line": 1, "kind": "function", "exported": True, "nested": False, "parameters": [],
            "returns": "number", "description": "Adds numbers", "bodyHash": hash, "uses": [], "types": []}]}]})


@pytest.fixture
def typescript(root):
    write(root, "reader.py", "print(open('out.txt').read())\n")
    write(root, "out.txt", ts_output("h1"))
    write(root, "src/a.ts", "export const sum = () => 1\n")
    conn = sqlite3.connect(os.path.join(root, ".aimfp-project", "user_preferences.db"))
    conn.execute("INSERT OR REPLACE INTO user_settings (setting_key, setting_value, scope) VALUES "
                 "('language_readers', ?, 'project')",
                 (json.dumps([{"extensions": [".ts"], "command": [sys.executable, "reader.py"]}]),))
    conn.commit()
    conn.close()
    return root


def approve(root):
    _effect_approve_reader(root, _effect_language_readers(root)[0][0])
    assert reconcile_paths(["src/a.ts"], project_root=root).success


def test_a_language_with_an_approved_reader_is_compared_too(typescript):
    approve(typescript)
    write(typescript, "out.txt", ts_output("h2"))
    assert "code changed since described: sum." in save(typescript, "src/a.ts", "export const sum = () => 2 \n")


def test_reader_files_wait_for_a_quiet_moment(typescript):
    approve(typescript)
    write(typescript, "out.txt", ts_output("h2"))
    later = []
    assert save(typescript, "src/a.ts", "export const sum = () => 2 \n", check_later=later.append) is None
    assert later == ["src/a.ts"]
    save(typescript, "src/app.py", CHANGED, check_later=later.append)
    assert later == ["src/a.ts"] and message(typescript, "src/app.py")      # Python is compared at once


def test_without_approval_the_reader_does_not_run_and_nothing_is_claimed(typescript):
    write(typescript, "reader.py", "open('ran', 'w')\n")
    assert save(typescript, "src/a.ts", "export const sum = () => 2 \n") is None
    assert not os.path.exists(os.path.join(typescript, "ran"))


def test_a_burst_of_saves_is_one_batch():
    batches = []
    add = _effect_quiet_batch(batches.append, quiet=0.1)
    for path in ("b.ts", "a.ts", "b.ts"):
        add(path)
    deadline = time.time() + 5
    while not batches and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.15)
    assert batches == [("a.ts", "b.ts")]
