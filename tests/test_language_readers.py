"""Language readers: format, approval, and every check on their output (task 80)."""
import json
import os
import sqlite3
import sys
import time

import pytest

from aimfp.database.connection import clear_project_root_cache
from aimfp.helpers.audit.apply_fixes import apply_audit_fixes
from aimfp.helpers.audit.tracking_audit import audit_tracking
from aimfp.helpers.catalog import reader_config, reader_run
from aimfp.helpers.catalog.extract import ExtractedFunction, function_parameter_mismatches
from aimfp.helpers.catalog.reader_cli import run_readers_command
from aimfp.helpers.catalog.reader_config import LanguageReader, parse_language_readers, reader_fingerprint
from aimfp.helpers.catalog.reader_format import parse_reader_output
from aimfp.helpers.catalog.reconcile import reconcile_paths
from aimfp.helpers.catalog.scan import scan_source_tree
from aimfp.helpers.orchestrators.entry_points import aimfp_init
from aimfp.helpers.project.functions_1 import finalize_functions, reserve_functions
from aimfp.helpers.project.functions_2 import update_function


def decl(name, *, kind="function", exported=True, nested=False, params=(), returns=None, uses=(), types=(),
         hash="h1", doc=""):
    return {"name": name, "line": 1, "kind": kind, "exported": exported, "nested": nested,
            "parameters": [{"name": n, "fields": [], "type": t, "required": r} for n, t, r in params],
            "returns": returns, "description": doc, "bodyHash": hash,
            "uses": [{"path": p, "name": n, "how": h} for p, n, h in uses],
            "types": [{"path": p, "name": n, "where": w} for p, n, w in types]}


def ts_type(name, exported=True):
    return {"name": name, "line": 1, "exported": exported, "description": "", "definition": {"id": "string"}}


A, B = "src/a.ts", "src/b.ts"


def base_output():
    """b.total(order) calls a.price through the private helper lineOf; both name a's Order."""
    return {"format": 1, "language": "typescript", "files": [
        {"path": A, "error": None, "types": [ts_type("Order")], "declarations": [
            decl("price", params=[("order", "Order", True)], returns="number", doc="Prices an order",
                 types=[(A, "Order", ["parameters"])]),
            decl("RATES", kind="value")]},
        {"path": B, "error": None, "types": [], "declarations": [
            decl("total", params=[("order", "Order", True), ("tax", "number", False)], returns="number",
                 doc="Adds up an order", uses=[(B, "lineOf", "call")], types=[(A, "Order", ["parameters", "body"])]),
            decl("lineOf", exported=False, uses=[(A, "price", "call"), (A, "RATES", "borrow")])]},
    ]}


READER = "import sys\nsys.stdout.write(open('reader-output.txt').read())\n"


@pytest.fixture(autouse=True)
def own_config_folder(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))


@pytest.fixture
def root(tmp_path):
    clear_project_root_cache()
    assert aimfp_init(str(tmp_path), init_git=False).success
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("export const price = 1\n")
    (tmp_path / "src" / "b.ts").write_text("export const total = 1\n")
    (tmp_path / "reader.py").write_text(READER)
    says(tmp_path, base_output())
    configure(tmp_path, [sys.executable, "reader.py"])
    yield str(tmp_path)
    clear_project_root_cache()


def says(root, output):
    """The reader's next answer; a source file is touched so the last answer is not reused."""
    text = output if isinstance(output, str) else json.dumps(output)
    with open(os.path.join(str(root), "reader-output.txt"), "w") as f:
        f.write(text)
    stamp = time.time_ns()
    os.utime(os.path.join(str(root), "reader.py"), ns=(stamp, stamp))


def configure(root, command, extensions=(".ts",)):
    conn = sqlite3.connect(os.path.join(str(root), ".aimfp-project", "user_preferences.db"))
    conn.execute("INSERT OR REPLACE INTO user_settings (setting_key, setting_value, scope) VALUES (?, ?, 'project')",
                 ("language_readers", json.dumps([{"extensions": list(extensions), "command": command}])))
    conn.commit()
    conn.close()


def approve(root):
    said = []
    assert run_readers_command("approve", root, True, lambda _: "approve", said.append) == 0
    return "\n".join(said)


def sql(root, text, *args):
    conn = sqlite3.connect(os.path.join(root, ".aimfp-project", "project.db"))
    try:
        rows = conn.execute(text, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


@pytest.fixture
def tracked(root):
    """Both files tracked from the reader's answer, exported names only, fully described."""
    approve(root)
    result = reconcile_paths([A, B], include_private=False, project_root=root)
    assert result.success, result.error
    sql(root, "INSERT INTO types_functions (type_id, function_id, role) "
              "SELECT t.id, f.id, 'accessor' FROM types t, functions f")
    sql(root, "UPDATE types SET description = 'An order'")
    return root


def audit(root, **kwargs):
    r = audit_tracking(project_root=root, **({"paths": [A, B], "include": ["functions", "interactions", "descriptions"]} | kwargs))
    assert r.success, r.error
    return r


# -- the format -----------------------------------------------------------------

@pytest.mark.parametrize("text, why", [
    ("oops", "not JSON"),
    ("[]", "files list"),
    ('{"format": 2, "files": []}', "format 2"),
    ('{"format": 1, "files": [{"path": "/etc/x", "declarations": [], "types": []}]}', "relative"),
    ('{"format": 1, "files": [{"path": "../x", "declarations": [], "types": []}]}', "relative"),
    ('{"format": 1, "files": [{"path": "a.ts", "types": []}]}', "'declarations' is missing"),
    ('{"format": 1, "files": [3]}', "file 0"),
])
def test_malformed_output_is_refused_whole_with_a_reason(text, why):
    files, problem = parse_reader_output(text)
    assert files == {} and why in problem


def test_one_bad_declaration_refuses_everything():
    data = base_output()
    del data["files"][1]["declarations"][0]["bodyHash"]
    files, problem = parse_reader_output(json.dumps(data))
    assert files == {} and B in problem


def params(*items, signature="flexible"):
    return ExtractedFunction(name="f", line=1, signature=signature, parameters=tuple(items))


@pytest.mark.parametrize("recorded, code, agrees", [
    ([{"name": "a"}], [{"name": "a", "required": True}], True),
    ([{"name": "b"}], [{"name": "a", "required": True}], False),
    ([{"name": "a?"}], [{"name": "a", "required": False}], True),
    ([{"name": "...rest"}], [{"name": "rest", "required": False}], True),
    ([{"name": "unused"}], [{"name": "_unused", "required": True}], True),
    ([{"name": "props"}], [{"name": "{ a, b }", "fields": ["a", "b"], "required": True}], True),
    ([{"name": "a"}, {"name": "b"}], [{"name": "{ a, b }", "fields": ["a", "b"], "required": True}], True),
    ([{"name": "a"}, {"name": "c"}], [{"name": "{ a, b }", "fields": ["a", "b"], "required": True}], False),
    ([], [{"name": "{ a, b }", "fields": ["a", "b"], "required": True}], False),
    ([{"name": "a", "required": True}], [{"name": "a", "required": False}], False),
])
def test_parameters_accept_what_a_person_would_record(recorded, code, agrees):
    assert (function_parameter_mismatches(recorded, params(*code)) == ()) is agrees


def test_python_parameters_stay_exact():
    fn = params({"name": "_unused", "default": None}, signature="exact")
    assert function_parameter_mismatches([{"name": "unused"}], fn)


# -- the setting ----------------------------------------------------------------

@pytest.mark.parametrize("entry, why", [
    ({"extensions": [".ts"], "command": "node read.ts"}, "list of strings"),
    ({"extensions": [".py"], "command": ["x"]}, "reads itself"),
    ({"extensions": [".zz"], "command": ["x"]}, "does not track"),
    ({"command": ["x"]}, "extensions"),
    (5, "not an object"),
])
def test_unusable_entries_say_why_and_leave_the_others(entry, why):
    good = {"extensions": [".rs"], "command": ["cargo", "x"]}
    readers, problems = parse_language_readers(json.dumps([entry, good]))
    assert [r.extensions for r in readers] == [(".rs",)]
    assert why in problems[0]


def test_no_setting_means_no_readers():
    assert parse_language_readers(None) == ((), ()) and parse_language_readers("[]") == ((), ())


# -- approval -------------------------------------------------------------------

def test_an_unapproved_reader_never_runs(root):
    marker = os.path.join(root, "ran")
    with open(os.path.join(root, "reader.py"), "w") as f:
        f.write(f"open({marker!r}, 'w').write('x')\n" + READER)
    reconcile_paths([A], project_root=root)
    scan_source_tree(module_path="src", project_root=root)
    r = audit(root)
    assert not os.path.exists(marker)
    assert "aimfp readers approve" in r.scope["not_checked"][0]["reason"]
    assert r.clean is False


def test_approval_needs_a_terminal_and_the_typed_word(root):
    said = []
    assert run_readers_command("approve", root, False, lambda _: "approve", said.append) == 1
    assert run_readers_command("approve", root, True, lambda _: "yes", said.append) == 1
    assert not os.path.exists(reader_config._effect_approvals_path())
    assert '"reader.py"' in "\n".join(said)     # the person saw the exact command
    assert "described 2 file(s)" in approve(root)


def test_approval_is_for_this_command_in_this_folder_only(root, tmp_path_factory):
    approve(root)
    reader = reader_config._effect_language_readers(root)[0][0]
    assert reader_config._effect_is_approved(root, reader)
    assert not reader_config._effect_is_approved(str(tmp_path_factory.mktemp("clone")), reader)
    configure(root, [sys.executable, "reader.py", "--more"])
    assert audit(root, paths=[A]).scope == audit(root, paths=[A]).scope
    changed = reader_config._effect_language_readers(root)[0][0]
    assert not reader_config._effect_is_approved(root, changed)
    assert reader_fingerprint(reader) != reader_fingerprint(LanguageReader((".ts", ".tsx"), reader.command))


def test_the_approval_is_kept_outside_the_project(root):
    approve(root)
    path = reader_config._effect_approvals_path()
    assert not os.path.realpath(path).startswith(os.path.realpath(root))


def test_revoking_stops_the_reader(tracked):
    assert run_readers_command("revoke", tracked, False, input, lambda _: None) == 0
    assert "not approved" in audit(tracked).scope["not_checked"][0]["reason"]


def test_a_shell_is_never_involved(root):
    approve(root)
    configure(root, ["echo", "$(touch ran); touch ran"])
    approve(root)
    audit(root, paths=[A])
    assert not os.path.exists(os.path.join(root, "ran"))


# -- a reader that fails proves nothing -------------------------------------------

@pytest.mark.parametrize("script, why", [
    ("import sys\nsys.stderr.write('boom')\nsys.exit(3)\n", "exit code 3: boom"),
    ("print('hello')\n", "not JSON"),
    ("print('{\"format\": 9, \"files\": []}')\n", "format 9"),
    ("print('{\"format\": 1, \"files\": []}')\n", "did not describe this file"),
])
def test_a_failing_reader_reports_why_and_calls_nothing_stale(tracked, script, why):
    with open(os.path.join(tracked, "reader.py"), "w") as f:
        f.write(script)
    r = audit(tracked)
    assert why in r.scope["not_checked"][0]["reason"]
    assert not r.blocking and r.clean is False
    result = reconcile_paths([A, B], include_private=False, project_root=tracked)
    assert not result.functions_missing_in_source and not result.stale_interactions


def test_a_missing_program_and_a_hanging_one_are_reported(root):
    assert "could not be started" in reader_run._effect_run_command(root, ("no-such-program-x",))[1]
    script = "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
    began = time.time()
    assert "did not finish" in reader_run._effect_run_command(root, (sys.executable, "-c", script), timeout=0.5)[1]
    assert time.time() - began < 10


def test_a_file_the_reader_could_not_read_is_not_judged(tracked):
    data = base_output()
    data["files"][1] = {"path": B, "error": "syntax error on line 3", "declarations": [], "types": []}
    says(tracked, data)
    r = audit(tracked)
    assert not r.blocking
    assert "syntax error" in r.scope["not_checked"][0]["reason"]


def test_an_answer_is_reused_until_a_source_file_changes(tracked):
    before = reader_run._effect_read_cached.cache_info().misses
    audit(tracked)
    audit(tracked)
    assert reader_run._effect_read_cached.cache_info().misses == before
    says(tracked, base_output())
    audit(tracked)
    assert reader_run._effect_read_cached.cache_info().misses == before + 1


# -- the checks -----------------------------------------------------------------

def test_reconcile_catalogs_everything_the_reader_gives(tracked):
    (params_json, returns, purpose, digest), = sql(
        tracked, "SELECT parameters, returns, purpose, source_hash FROM functions WHERE name = 'total'")
    assert [(p["name"], p["type"], p["required"]) for p in json.loads(params_json)] == [
        ("order", "Order", True), ("tax", "number", False)]
    assert json.loads(returns) == {"type": "number"}
    assert (purpose, digest) == ("Adds up an order", "h1")
    assert sql(tracked, "SELECT definition_json FROM types")[0][0] == '{"id": "string"}'
    edges = sql(tracked, "SELECT s.name, t.name, i.description FROM interactions i "
                         "JOIN functions s ON s.id = i.source_function_id "
                         "JOIN functions t ON t.id = i.target_function_id")
    assert edges == [("total", "price", "total calls price (a.ts) via lineOf")]


def test_a_correctly_tracked_project_is_clean(tracked):
    r = audit(tracked)
    assert r.clean is True, r.counts
    assert "not_checked" not in r.scope


def test_missing_and_stale_rows_are_found_and_fixed(tracked):
    data = base_output()
    data["files"][0]["declarations"][0] = decl("cost", params=[("order", "Order", True)], returns="number")
    data["files"][1]["declarations"] = [
        decl("total", params=[("order", "Order", True)], returns="number", hash="h2", doc="Adds up an order",
             uses=[(A, "RATES", "borrow")], types=[(A, "Order", ["parameters"])])]
    says(tracked, data)
    r = audit(tracked)
    assert {"missing_functions", "stale_functions", "param_mismatch", "stale_interactions"} == set(r.blocking)
    assert "stale_descriptions" in r.warnings
    fixed = apply_audit_fixes("test", report=r.report_path, project_root=tracked,
                              apply=["stale_functions", "param_mismatch", "stale_interactions"])
    assert fixed.success and fixed.skipped_count == 0, fixed
    assert reconcile_paths([A, B], include_private=False, project_root=tracked).success
    assert not {"stale_functions", "param_mismatch", "stale_interactions", "missing_functions"} & set(
        audit(tracked).counts)


def test_a_tracked_value_exists_and_is_never_asked_for(tracked):
    assert "missing_functions" not in audit(tracked).counts
    file_id = sql(tracked, "SELECT id FROM files WHERE path = ?", A)[0][0]
    sql(tracked, "INSERT INTO functions (name, file_id, purpose, parameters, returns) "
                 "VALUES ('RATES', ?, 'Rate table by zone', '[]', '{}')", file_id)
    r = audit(tracked)
    assert "stale_functions" not in r.counts
    assert r.counts["missing_interactions"] == 1        # total borrows it through lineOf


def test_missing_type_links_come_from_signatures(tracked):
    sql(tracked, "DELETE FROM types_functions")
    r = audit(tracked, full=["missing_type_links"])
    found = {(f["function"], f["type"], f["role"]) for f in r.findings["missing_type_links"]["sample"]}
    assert found == {("price", "Order", "accessor"), ("total", "Order", "accessor")}


def test_an_edge_the_reader_cannot_see_is_unconfirmed_not_stale(tracked):
    with open(os.path.join(tracked, "src", "c.py"), "w") as f:
        f.write('def report(x: int) -> int:\n    """Pure: Same."""\n    return x\n')
    reconcile_paths(["src/c.py"], project_root=tracked)
    sql(tracked, "INSERT INTO interactions (source_function_id, target_function_id, interaction_type) "
                 "SELECT s.id, t.id, 'call' FROM functions s, functions t WHERE s.name = 'total' AND t.name = 'report'")
    r = audit(tracked)
    assert "stale_interactions" not in r.counts and r.counts["unconfirmed_interactions"] == 1


def test_what_a_nested_helper_uses_belongs_to_the_function_around_it(tracked):
    data = base_output()
    data["files"][1]["declarations"] = [
        decl("total", params=[("order", "Order", True), ("tax", "number", False)], returns="number",
             uses=[(B, "inner", "call")], types=[(A, "Order", ["parameters"])]),
        decl("inner", exported=False, nested=True, uses=[(A, "price", "call")])]
    says(tracked, data)
    assert audit(tracked).counts["stale_interactions"] == 1


def test_a_reader_that_supplies_less_is_checked_for_less(tracked):
    data = base_output() | {"provides": ["parameters", "types"]}
    for f in data["files"]:
        for d in f["declarations"]:
            d["uses"], d["types"], d["bodyHash"] = [], [], ""
    says(tracked, data)
    r = audit(tracked)
    assert not r.blocking and not r.warnings
    assert r.clean is False
    assert r.scope["not_checked"][0]["checked"] == "all but hashes, type_links, uses"


def test_a_wrapped_function_exists_without_a_signature_to_compare(tracked):
    data = base_output()
    data["files"][0]["declarations"][0] |= {"kind": "wrapped", "parameters": []}
    says(tracked, data)
    assert "param_mismatch" not in audit(tracked).counts


def test_scan_source_tree_uses_the_reader(tracked):
    files = {f["path"]: f for f in scan_source_tree(module_path="src", project_root=tracked).files}
    assert files[A]["fidelity"] == "full"
    assert files[B]["functions"][0]["returns"] == {"type": "number"}


# -- recording ------------------------------------------------------------------

def test_finalize_checks_names_and_parameters_and_records_the_hash(root):
    approve(root)
    assert reconcile_paths([A], include_private=False, project_root=root).success
    file_id = sql(root, "SELECT id FROM files WHERE path = ?", A)[0][0]
    sql(root, "DELETE FROM functions")
    ids = reserve_functions([{"name": n, "file_id": file_id, "skip_id_naming": True} for n in ("price", "prize")],
                            project_root=root).ids
    r = finalize_functions([
        {"function_id": ids[0], "name": "price", "file_id": file_id, "purpose": "Prices an order",
         "parameters": [{"name": "cart", "type": "Order"}], "returns": {"type": "number"}, "skip_id_naming": True},
        {"function_id": ids[1], "name": "prize", "file_id": file_id, "purpose": "Not in the file",
         "parameters": [], "returns": {"type": "number"}, "skip_id_naming": True}], project_root=root)
    assert r.success, r.error
    assert any("PARAM CHECK 'price'" in w for w in r.warnings)
    assert any("prize" in w for w in r.warnings)
    assert sql(root, "SELECT source_hash FROM functions WHERE name = 'price'")[0][0] == "h1"


def test_updating_a_description_settles_it(tracked):
    data = base_output()
    data["files"][1]["declarations"][0]["bodyHash"] = "h2"
    says(tracked, data)
    assert audit(tracked).counts["stale_descriptions"] == 1
    fid = sql(tracked, "SELECT id FROM functions WHERE name = 'total'")[0][0]
    assert update_function(fid, purpose="Adds up an order with tax", project_root=tracked).success
    assert "stale_descriptions" not in audit(tracked).counts
