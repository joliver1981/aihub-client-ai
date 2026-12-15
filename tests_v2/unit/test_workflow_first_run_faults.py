"""Three engine faults that broke AI-built workflows on their first file (2026-12-15).

The same request was given to two models, five builds each; 8 of 10 workflows
failed or produced no summary, always for one of these reasons:
  1. an Automation step reported no files when the automation wrote them to a
     folder passed as an input, while the node reference promised the list;
  2. in a Set Variable formula, '${name}' inside quotes gave the variable's
     NAME instead of its value, silently;
  3. a formula that failed was logged as a warning and its own text was used
     as the value: a file named "worklistFiles[0].rsplit('.', 1)..." landed in
     the app folder and the run still said Completed.
The formulas below are the ones the models wrote. Plain text typed into a
field marked as an expression must keep working, so that is pinned as well.
"""
from __future__ import annotations

import datetime
import os
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def engine(monkeypatch):
    from workflow_execution import WorkflowExecutionEngine

    monkeypatch.delenv("WORKFLOW_STRICT_FORMULAS", raising=False)
    monkeypatch.delenv("WORKFLOW_FILES_FROM_INPUT_FOLDERS", raising=False)
    e = WorkflowExecutionEngine(connection_string="fake-dsn")
    e.logged = []
    monkeypatch.setattr(e, "log_execution", lambda *a, **kw: e.logged.append(a))
    monkeypatch.setattr(e, "_update_workflow_variable", lambda *a, **kw: None)
    monkeypatch.setattr(e, "get_db_connection", lambda: MagicMock())
    return e


def _warnings(engine):
    return [a[3] for a in engine.logged if len(a) >= 4 and a[2] == "warning"]


def _set(engine, expr, variables, flag=True, source="direct"):
    node = {"id": "sv", "type": "Set Variable",
            "config": {"variableName": "out", "valueSource": source, "valueExpression": expr,
                       "evaluateAsExpression": flag}}
    return engine._execute_set_variable_node("e1", node, variables)


PATH = r"C:\data\new reports\1710\outbox\Week48_Dispute_Worklist_20261215.xlsx"


# ------------------------------------------------ 2. placeholders inside quotes

class TestQuotedPlaceholders:
    @pytest.mark.parametrize("source", ["direct", "expression"])
    def test_raw_string_regex_formula(self, engine, source):
        v = {"worklistPath": PATH}
        r = _set(engine, r"""re.sub(r'\.xlsx$', '_Summary.txt', r"${worklistPath}")""", v, source=source)
        assert r["success"] is True
        assert v["out"] == PATH[:-5] + "_Summary.txt"

    def test_file_stem_formula(self, engine):
        v = {"SourceFile": r"C:\in\ab12__Tallowmere_Week48.xlsx"}
        r = _set(engine, "'${SourceFile}'.replace(chr(92), '/').split('/')[-1].rsplit('.', 1)[0].split('__', 1)[-1]", v)
        assert r["success"] is True and v["out"] == "Tallowmere_Week48"

    @pytest.mark.parametrize("value", ["it's \"quoted\"", "line1\nline2", "back\\slash\\new", "{braces} ${x}", ""])
    def test_any_value_is_safe_inside_quotes(self, engine, value):
        v = {"name": value}
        assert _set(engine, "'[' + '${name}' + ']'", v)["success"] is True
        assert v["out"] == f"[{value}]"

    def test_nested_path_list_and_boolean(self, engine):
        v = {"r": {"items": [{"id": 7}], "ok": True}}
        assert _set(engine, "'${r.items[0].id}|${r.ok}'.upper()", v)["success"] is True
        assert v["out"] == "7|TRUE"

    def test_unquoted_placeholders_unchanged(self, engine):
        v = {"a": 2, "b": 3, "rows": [{"n": 1}, {"n": 5}]}
        assert _set(engine, "${a} + ${b}", v)["success"] and v["out"] == 5
        assert _set(engine, "[r for r in ${rows} if r['n'] > 2]", v)["success"] and v["out"] == [{"n": 5}]

    def test_fstring_text_gets_the_value(self, engine):
        # Saved workflow 1418: used to give "collections_export_currentDate.csv"
        v = {"currentDate": "20261215", "rows": [1, 2]}
        assert _set(engine, 'f"export_${currentDate}_{len(${rows})}.csv"', v)["success"] is True
        assert v["out"] == "export_20261215_2.csv"

    def test_fstring_field_keeps_python_meaning(self, engine):
        v = {"d": {"no": "A1"}, "total": 1234.5}
        assert _set(engine, """f'{${d}["no"]}'""", v)["success"] and v["out"] == "A1"
        assert _set(engine, 'f"Total: ${total:,.2f} {{x}}"', v)["success"] and v["out"] == "Total: $1,234.50 {x}"

    def test_unknown_name_in_quotes_is_reported(self, engine):
        v = {}
        assert _set(engine, "'${missing}'.strip()", v)["success"] is True
        assert v["out"] == "${missing}"
        assert any("missing" in w and "could not be resolved" in w for w in _warnings(engine))


# ------------------------------------------------ 3. a formula that fails

class TestFailedFormulaStopsTheStep:
    @pytest.mark.parametrize("expr", [
        "worklistFiles[0].rsplit('.', 1)[0] + '_Summary.txt'",
        "${worklistFiles}[0]",
        "[f for f in worklistFiles if str(f).lower().endswith('.xlsx')][0]",
        "re.sub(r'\\.xlsx$', '_Summary.txt', [f for f in worklistFiles if str(f).lower().endswith('.xlsx')][0], flags=re.I)",
    ])
    @pytest.mark.parametrize("source", ["direct", "expression"])
    def test_empty_list_formulas(self, engine, expr, source):
        v = {"worklistFiles": []}
        r = _set(engine, expr, v, source=source)
        assert r["success"] is False
        assert "out" not in v                                   # nothing carries the formula's text onwards
        assert "list index out of range" in r["error"]
        assert "worklistFiles = []" in r["error"]               # the reason, not only the symptom

    @pytest.mark.parametrize("expr,v", [
        ("data['Summary']", {"data": {"Lines": 1}}),            # KeyError
        ("int(${qty}) * 2", {"qty": "n/a"}),                    # ValueError
        ("len(rows)", {}),                                      # misspelled / missing variable
        ("workListFile[0] + '.txt'", {"worklistFile": ["a"]}),  # wrong capitals
        ("[x for x in ${rows} if x >", {"rows": [1]}),          # broken Python, marked as an expression
        ('f"Total {nope}"', {}),
    ])
    def test_other_real_formulas(self, engine, expr, v):
        r = _set(engine, expr, v)
        assert r["success"] is False and "out" not in v

    def test_long_values_are_shortened_in_the_message(self, engine):
        r = _set(engine, "rows[5]['x']", {"rows": [{"x": "y" * 5000}]})
        assert r["success"] is False and len(r["error"]) < 700

    def test_switch_restores_the_old_behaviour(self, engine, monkeypatch):
        monkeypatch.setenv("WORKFLOW_STRICT_FORMULAS", "false")
        v = {"worklistFiles": []}
        r = _set(engine, "worklistFiles[0] + '.txt'", v)
        assert r["success"] is True and v["out"] == "worklistFiles[0] + '.txt'"


class TestPlainTextStillWorks:
    """The box is also ticked on fields that hold plain text; those always fell back to the text."""

    @pytest.mark.parametrize("expr,expected", [
        ("Hello ${name}", "Hello World"),
        ("active", "active"),
        ("high-priority", "high-priority"),
        ("terms and conditions", "terms and conditions"),
        ("Total (USD)", "Total (USD)"),
        ("red, green, blue", "red, green, blue"),
        ("[Draft]", "[Draft]"),
        ("report.pdf", "report.pdf"),
        (r"C:\Reports\${name}.xlsx", r"C:\Reports\World.xlsx"),
        ("${folder}/${name}", "out/World"),
        ("Customer's ${name}", "Customer's World"),
        ("2026 Report: ${name}!", "2026 Report: World!"),
    ])
    def test_text_marked_as_expression(self, engine, expr, expected):
        v = {"name": "World", "folder": "out"}
        r = _set(engine, expr, v)
        assert r["success"] is True and v["out"] == expected

    @pytest.mark.parametrize("expr", [
        "Please send the max (10) items per day",
        "Pick any (or all) of these",
    ])
    def test_sentences_not_marked_as_expression(self, engine, expr):
        v = {}
        assert _set(engine, expr, v, flag=False)["success"] is True
        assert v["out"] == expr


# ------------------------------------------------ dates, used by 13 saved formulas

class TestDatesInFormulas:
    @pytest.mark.parametrize("expr,fmt", [
        ("datetime.now().strftime('%Y%m%d')", "%Y%m%d"),
        ("datetime.datetime.now().strftime('%Y%m%d')", "%Y%m%d"),
        ("__import__('datetime').datetime.now().strftime('%Y%m%d')", "%Y%m%d"),
    ])
    def test_the_three_spellings(self, engine, expr, fmt):
        v = {}
        assert _set(engine, expr, v)["success"] is True
        datetime.datetime.strptime(v["out"], fmt)

    def test_reading_a_date_from_text(self, engine):
        v = {"d": "12/15/2026"}
        assert _set(engine, "datetime.strptime('${d}', '%m/%d/%Y').strftime('%Y-%m-%d')", v)["success"] is True
        assert v["out"] == "2026-12-15"

    def test_a_date_is_stored_as_text(self, engine):
        v = {}
        assert _set(engine, "datetime.date(2026, 12, 15) - datetime.timedelta(days=1)", v)["success"] is True
        assert v["out"] == "2026-12-14"
        assert _set(engine, "datetime.datetime(2026, 12, 15, 8, 30)", v)["success"] is True
        assert v["out"] == "2026-12-15T08:30:00"

    def test_a_workflow_variable_called_datetime_wins(self, engine):
        v = {"datetime": "mine"}
        assert _set(engine, "datetime.upper()", v)["success"] and v["out"] == "MINE"

    def test_other_imports_are_refused(self, engine):
        r = _set(engine, "__import__('os').getcwd()", {})
        assert r["success"] is False and "not available" in r["error"]


# ------------------------------------------------ 1. files an automation wrote elsewhere

class _Runner:
    write, result = None, {}

    def __init__(self, manager=None):
        pass

    def run(self, automation_id, inputs=None, trigger=None):
        files = type(self).write(inputs) if type(self).write else []
        return {"status": "success", "run_id": "r1", "exit_code": 0, "output_files": files,
                "workdir": inputs.get("_wd") or r"C:\runs\r1", **type(self).result}


@pytest.fixture
def automation(engine, monkeypatch):
    import automations.manager as mgr
    import automations.runner as rn

    fake = MagicMock()
    fake.get_automation.return_value = {"name": "Engine", "pinned_version": 3}
    fake.list_automations.return_value = [{"name": "Engine", "automation_id": "a1"}]
    monkeypatch.setattr(mgr, "AutomationManager", lambda: fake)
    cls = type("R", (_Runner,), {})
    monkeypatch.setattr(rn, "AutomationRunner", cls)

    def go(write, inputs, variables=None, result=None):
        cls.write, cls.result = staticmethod(write), result or {}
        v = dict(variables or {})
        node = {"id": "n3", "type": "Automation",
                "config": {"automationName": "Engine", "inputs": inputs, "filesVariable": "files",
                           "outputVariable": "res", "allowUnverified": True}}
        return engine._execute_automation_node("e1", node, v), v
    return go


class TestAutomationFiles:
    def test_file_written_to_a_folder_input_is_listed(self, automation, tmp_path):
        out = tmp_path / "outbox"; out.mkdir()
        (out / "older.xlsx").write_text("old")
        src = tmp_path / "in.xlsx"; src.write_text("in")

        def write(i):
            (out / "Worklist.xlsx").write_text("new")
            return []
        r, v = automation(write, {"input_file": str(src), "output_dir": "${o}"}, {"o": str(out)})
        assert r["success"] is True
        assert v["files"] == [str(out / "Worklist.xlsx")]        # not the older file, not the input
        assert v["res"]["output_files"] == v["files"]

    def test_rewritten_file_counts(self, automation, tmp_path):
        f = tmp_path / "Worklist.xlsx"; f.write_text("old")
        os.utime(f, (1_600_000_000, 1_600_000_000))
        _, v = automation(lambda i: f.write_text("new one") and [], {"output_dir": str(tmp_path)})
        assert v["files"] == [str(f)]

    def test_output_path_given_as_a_file(self, automation, tmp_path):
        f = tmp_path / "result.csv"
        _, v = automation(lambda i: f.write_text("a") and [], {"output_file": str(f)})
        assert v["files"] == [str(f)]

    def test_files_in_the_run_folder_are_exactly_as_before(self, automation, tmp_path):
        def write(i):
            (tmp_path / "copy.xlsx").write_text("x")
            return ["report.xlsx"]
        _, v = automation(write, {"output_dir": str(tmp_path)})
        assert v["files"] == [os.path.join(r"C:\runs\r1", "report.xlsx")]

    def test_a_moved_input_is_not_an_output(self, automation, tmp_path):
        inbox, done = tmp_path / "in", tmp_path / "done"
        inbox.mkdir(); done.mkdir(); (inbox / "a.pdf").write_text("pdf")
        _, v = automation(lambda i: os.rename(inbox / "a.pdf", done / "a.pdf") or [],
                          {"input_folder": str(inbox), "processed_folder": str(done)})
        assert v["files"] == []

    def test_office_lock_files_are_ignored(self, automation, tmp_path):
        _, v = automation(lambda i: (tmp_path / "~$Worklist.xlsx").write_text("x") and [], {"output_dir": str(tmp_path)})
        assert v["files"] == []

    @pytest.mark.parametrize("value", ["", "90", "relative/folder", "https://host/x", r"Z:\nowhere\at\all", None, 5, ["a"]])
    def test_inputs_that_are_not_paths(self, automation, value):
        r, v = automation(lambda i: [], {"x": value})
        assert r["success"] is True and v["files"] == []

    def test_switch_off(self, automation, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKFLOW_FILES_FROM_INPUT_FOLDERS", "false")
        _, v = automation(lambda i: (tmp_path / "w.xlsx").write_text("x") and [], {"output_dir": str(tmp_path)})
        assert v["files"] == []


class TestTheBuildsThatFailed:
    def test_sonnet_build_now_names_the_summary(self, engine, automation, tmp_path):
        """The wiring Sonnet wrote in all five builds, end to end over the two steps."""
        out = tmp_path / "outbox"; out.mkdir()
        _, v = automation(lambda i: (out / "W48_Worklist.xlsx").write_text("x") and [], {"output_dir": str(out)})
        v["worklistFiles"] = v.pop("files")
        r = _set(engine, "[f for f in worklistFiles if str(f).lower().endswith('.xlsx')][0].rsplit('.', 1)[0] + '_Summary.txt'", v)
        assert r["success"] is True and v["out"] == str(out / "W48_Worklist_Summary.txt")


# ------------------------------------------------ what the AI builders are told

def test_index_inside_the_braces_works_everywhere(engine):
    """The form the references teach; `${files}[0]` in a plain field is not an index."""
    v = {"files": [PATH]}
    assert engine._replace_variable_references("${files[0]}", v) == PATH
    assert _set(engine, "${files[0]}.rsplit('.', 1)[0] + '_Summary.txt'", v)["success"] is True
    assert v["out"] == PATH[:-5] + "_Summary.txt"
    assert _set(engine, "'${files[0]}'.upper()", v)["success"] and v["out"] == PATH.upper()


def test_skill_example_is_the_tested_form():
    import system_prompts as sp
    skill = os.path.join(os.path.dirname(sp.__file__), "agent_service", "product_skills", "aihub-workflow-authoring", "SKILL.md")
    text = open(skill, encoding="utf-8").read()
    assert "`${files[0]}.rsplit('.', 1)[0] + '_Summary.txt'`" in text
    assert "INSIDE the braces" in text and "INSIDE the braces" in open(sp.__file__, encoding="utf-8").read()


def test_references_tell_the_truth():
    import system_prompts as sp
    text = open(sp.__file__, encoding="utf-8").read()
    assert text.count("folder passed as an input") == 2
    assert "inside quotes it is the variable's value" in text and "the step fails and follows" in text
