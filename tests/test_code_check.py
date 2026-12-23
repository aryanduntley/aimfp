"""finalize_* and update_* report what the code has that is not recorded (task 81). They never record it."""
import os
import sqlite3

import pytest

from aimfp.database.connection import clear_project_root_cache
from aimfp.helpers.audit import code_check as code_check_module
from aimfp.helpers.orchestrators.entry_points import aimfp_init
from aimfp.helpers.project.files_1 import finalize_file, finalize_files
from aimfp.helpers.project.functions_1 import finalize_function, finalize_functions
from aimfp.helpers.project.functions_2 import update_function, update_functions_for_file
from aimfp.helpers.project.interactions import add_interactions
from aimfp.helpers.project.types_1 import finalize_type, finalize_types, update_type
from aimfp.helpers.project.types_2 import add_types_functions

ORDER = '''from dataclasses import dataclass

@dataclass(frozen=True)
class Order:
    """An order."""
    amount: int

def price(order: Order) -> int:
    """Pure: Price of an order."""
    return order.amount

def _private() -> int:
    return 1
'''
TOTAL = '''from pkg import price
from pkg.order import Order

def total(order: Order) -> int:
    """Pure: Price with tax."""
    return price(order) + 1
'''


@pytest.fixture
def root(tmp_path):
    clear_project_root_cache()
    assert aimfp_init(str(tmp_path), init_git=False).success
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("from .order import price\n")
    (tmp_path / "pkg" / "order.py").write_text(ORDER)
    (tmp_path / "pkg" / "total.py").write_text(TOTAL)
    yield str(tmp_path)
    clear_project_root_cache()


def sql(root, text, *args):
    conn = sqlite3.connect(os.path.join(root, ".aimfp-project", "project.db"))
    try:
        cursor = conn.execute(text, args)
        rows = cursor.fetchall() or cursor.lastrowid
        conn.commit()
        return rows
    finally:
        conn.close()


def add_file(root, path, language="python"):
    return sql(root, "INSERT INTO files (name, path, language, is_reserved, id_in_name) VALUES (?, ?, ?, 0, 0)",
               os.path.basename(path), path, language)


def reserve(root, table, name, file_id):
    if table == "types":
        return sql(root, "INSERT INTO types (name, file_id, is_reserved, id_in_name, definition_json) "
                         "VALUES (?, ?, 1, 0, '{\"amount\": \"int\"}')", name, file_id)
    return sql(root, f"INSERT INTO {table} (name, file_id, is_reserved, id_in_name) VALUES (?, ?, 1, 0)", name, file_id)


@pytest.fixture
def ids(root):
    order, total = add_file(root, "pkg/order.py"), add_file(root, "pkg/total.py")
    return {"init": add_file(root, "pkg/__init__.py"), "order_file": order, "total_file": total,
            "Order": reserve(root, "types", "Order", order), "price": reserve(root, "functions", "price", order),
            "total": reserve(root, "functions", "total", total)}


def fn(ids, name, file, **more):
    return {"function_id": ids[name], "name": name, "file_id": ids[file], "purpose": "Price of an order",
            "parameters": [{"name": "order", "type": "Order"}], "returns": {"type": "int"},
            "skip_id_naming": True, **more}


def count(root, table):
    return sql(root, f"SELECT COUNT(*) FROM {table}")[0][0]


def test_unrecorded_calls_and_type_links_are_named_but_not_recorded(root, ids):
    r = finalize_function(**fn(ids, "total", "total_file"), project_root=root)
    assert r.success, r.error
    # the call goes through the package's re-export
    assert r.code_check["missing_interactions"] == [
        (ids["total"], ids["price"], "call", "total calls price (order.py)")]
    (link,) = r.code_check["missing_type_links"]
    assert (link["type_id"], link["function_id"], link["role"]) == (ids["Order"], ids["total"], "accessor")
    assert count(root, "interactions") == 0 and count(root, "types_functions") == 0
    said = " ".join(r.return_statements)
    assert "add_interactions" in said and "add_types_functions" in said


def test_the_rows_can_be_passed_on_and_then_it_is_quiet(root, ids):
    check = finalize_function(**fn(ids, "total", "total_file"), project_root=root).code_check
    assert add_interactions(check["missing_interactions"], project_root=root).success
    assert add_types_functions([(x["type_id"], x["function_id"], x["role"]) for x in check["missing_type_links"]],
                               project_root=root).success
    r = finalize_function(**fn(ids, "total", "total_file"), project_root=root)
    assert r.code_check is None and r.return_statements == ()


def test_a_batch_reports_all_its_functions_together(root, ids):
    r = finalize_functions([fn(ids, "price", "order_file"), fn(ids, "total", "total_file")], project_root=root)
    assert len(r.code_check["missing_interactions"]) == 1
    assert {x["function"] for x in r.code_check["missing_type_links"]} == {"price", "total"}


def test_only_the_recorded_functions_are_reported(root, ids):
    r = finalize_function(**fn(ids, "price", "order_file"), project_root=root)
    assert "missing_interactions" not in r.code_check       # total's file is not part of this work
    assert {x["function"] for x in r.code_check["missing_type_links"]} == {"price"}


def test_a_caller_finalized_earlier_in_the_same_task_is_caught(root, ids):
    path = sql(root, "INSERT INTO completion_path (name, order_index) VALUES ('p', 99)")
    milestone = sql(root, "INSERT INTO milestones (completion_path_id, name) VALUES (?, 'm')", path)
    task = sql(root, "INSERT INTO tasks (milestone_id, name, status) VALUES (?, 't', 'in_progress')", milestone)
    sql(root, "INSERT INTO task_files (reference_table, reference_id, file_id) VALUES ('tasks', ?, ?)",
        task, ids["total_file"])
    r = finalize_function(**fn(ids, "price", "order_file"), project_root=root)
    assert [row[:2] for row in r.code_check["missing_interactions"]] == [(ids["total"], ids["price"])]


def test_updating_a_function_reports_too(root, ids):
    r = update_function(ids["total"], purpose="Price with tax", project_root=root)
    assert r.success and len(r.code_check["missing_interactions"]) == 1
    r = update_functions_for_file(ids["total_file"], [{"function_id": ids["total"], "purpose": "Price with tax"}],
                                  project_root=root)
    assert r.success and len(r.code_check["missing_interactions"]) == 1


def test_a_file_reports_public_names_nobody_tracks(root, ids):
    sql(root, "DELETE FROM functions WHERE name = 'price'")
    sql(root, "DELETE FROM types")
    r = finalize_file(ids["order_file"], "order.py", "pkg/order.py", "python", skip_id_naming=True, project_root=root)
    assert r.success, r.error
    assert r.code_check["untracked"] == [{"path": "pkg/order.py", "functions": ("price",), "types": ("Order",)}]


def test_a_file_reports_a_missing_flow_and_module(root, ids):
    sql(root, "INSERT INTO modules (name, path) VALUES ('pkg', 'pkg/')")
    r = finalize_files([{"file_id": ids["order_file"], "name": "order.py", "path": "pkg/order.py",
                         "language": "python", "skip_id_naming": True}], project_root=root)
    assert [g["file_id"] for g in r.code_check["outside_module"]] == [ids["order_file"]]
    assert [g["file_id"] for g in r.code_check["without_flow"]] == [ids["order_file"]]
    sql(root, "UPDATE files SET no_flow_reason = 'test'")
    sql(root, "INSERT INTO module_files (module_id, file_id) SELECT id, ? FROM modules", ids["order_file"])
    r = finalize_file(ids["order_file"], "order.py", "pkg/order.py", "python", skip_id_naming=True, project_root=root)
    assert r.code_check is None


def test_types_report_their_links_and_a_name_that_is_not_there(root, ids):
    r = finalize_type(ids["Order"], "Order", {"amount": "int"}, "An order", skip_id_naming=True, project_root=root)
    assert r.success, r.error
    assert {x["function"] for x in r.code_check["missing_type_links"]} == {"price"}
    assert "not_in_source" not in r.code_check
    r = finalize_types([{"type_id": ids["Order"], "name": "Ordre", "description": "An order", "skip_id_naming": True}], project_root=root)
    assert r.code_check["not_in_source"] == [{"type_id": ids["Order"], "name": "Ordre"}]
    assert "not_in_source" not in update_type(ids["Order"], name="Order", project_root=root).code_check


def test_a_language_without_a_reader_says_it_was_not_checked(root):
    with open(os.path.join(root, "pkg", "a.ts"), "w") as f:
        f.write("export const total = (x: number) => x\n")
    file_id = add_file(root, "pkg/a.ts", "typescript")
    ids = {"total": reserve(root, "functions", "total", file_id), "file": file_id}
    r = finalize_function(**fn(ids, "total", "file"), project_root=root)
    assert r.code_check == {"not_checked": ["pkg/a.ts: no reader is set up for typescript"]}
    assert "by reading it" in " ".join(r.return_statements)


def test_a_failing_check_never_fails_the_finalize(root, ids, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(code_check_module, "build_code_index", broken)
    r = finalize_function(**fn(ids, "total", "total_file"), project_root=root)
    assert r.success and "boom" in r.code_check["not_checked"][0]


def test_long_lists_are_cut_and_say_so():
    assert code_check_module.capped_rows(tuple(range(41))) == {"rows": list(range(40)), "more": 1}
    assert code_check_module.capped_rows((1, 2)) == [1, 2]
