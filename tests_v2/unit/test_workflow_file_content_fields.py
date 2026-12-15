"""File step: write ONE FIELD of an earlier result (2026-12-15).

An AI-built workflow let AI Extract write a summary and gave the File step that
field. 2 of 15 complete test builds failed there, the report went to the failed
folder and no summary was saved:
  - contentSource "variable" with "${reviewSummary.Summary}": only a plain
    variable name was accepted, though every ${...} text field reads paths;
  - contentSource "previous" with "Summary": AI Extract hands its fields on
    under "extraction", so the field name alone was not found.
Both always failed before, so only an error becomes a result here. What worked
must give exactly the same text as before: that is pinned below too.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def engine(monkeypatch):
    from workflow_execution import WorkflowExecutionEngine

    e = WorkflowExecutionEngine(connection_string="fake-dsn")
    monkeypatch.setattr(e, "log_execution", lambda *a, **kw: None)
    monkeypatch.setattr(e, "_update_workflow_variable", lambda *a, **kw: None)
    monkeypatch.setattr(e, "get_db_connection", lambda: MagicMock())
    return e


def _content(engine, variables, **config):
    return engine._get_file_content_from_source("e1", "n6", config, variables)


SUMMARY = "Reviewed 154 deductions.\nDispute $35,062.40 — \"most\" of it is past its deadline."
EXTRACTED = {"Summary": SUMMARY, "Total Deducted": 44311.48, "Reasons": [{"code": "R1"}, {"code": "R2"}], "Note": None}


class TestOneFieldOfAVariable:
    @pytest.mark.parametrize("ref", ["${reviewSummary.Summary}", "reviewSummary.Summary", " ${reviewSummary.Summary} "])
    def test_the_spellings_the_models_wrote(self, engine, ref):
        assert _content(engine, {"reviewSummary": EXTRACTED}, contentSource="variable", contentVariable=ref) == SUMMARY

    @pytest.mark.parametrize("ref,expected", [
        ("${r.Reasons[1].code}", "R2"),
        ("${r.Total Deducted}", "44311.48"),
        ("${files[0]}", "C:\\out\\a.xlsx"),
        ("files[1]", "C:\\out\\b.xlsx"),
    ])
    def test_paths_lists_and_names_with_spaces(self, engine, ref, expected):
        v = {"r": EXTRACTED, "files": ["C:\\out\\a.xlsx", "C:\\out\\b.xlsx"]}
        assert _content(engine, v, contentSource="variable", contentVariable=ref) == expected

    def test_a_structured_field_is_json_like_a_structured_variable(self, engine):
        got = _content(engine, {"r": EXTRACTED}, contentSource="variable", contentVariable="${r.Reasons}")
        assert got == json.dumps(EXTRACTED["Reasons"], indent=2)

    def test_a_variable_kept_as_json_text(self, engine):
        v = {"r": json.dumps(EXTRACTED)}
        assert _content(engine, v, contentSource="variable", contentVariable="${r.Summary}") == SUMMARY

    @pytest.mark.parametrize("ref", ["${reviewSummary.Sumary}", "${reviewSummary.Note}", "${reviewSummary.Reasons[9]}"])
    def test_a_field_that_is_not_there_still_fails(self, engine, ref):
        """Never write the whole object, 'null' or nothing in its place."""
        with pytest.raises(ValueError, match="reviewSummary") as err:
            _content(engine, {"reviewSummary": EXTRACTED}, contentSource="variable", contentVariable=ref)
        assert "Summary" in str(err.value)          # names the fields there are

    @pytest.mark.parametrize("ref", ["${nothing.Summary}", "nothing", "${nothing}", "", "Summary: ${reviewSummary.Summary}"])
    def test_an_unknown_variable_still_fails(self, engine, ref):
        with pytest.raises(ValueError, match="not found"):
            _content(engine, {"reviewSummary": EXTRACTED}, contentSource="variable", contentVariable=ref)


class TestPreviousStepIsAnAIExtract:
    PREV = {"extraction": EXTRACTED, "mode": "text"}

    @pytest.mark.parametrize("path,expected", [
        ("Summary", SUMMARY), ("Reasons[1].code", "R2"),
        ("extraction.Summary", SUMMARY),            # the full path, as before
        ("mode", "text"),                           # the step's own keys come first, as before
    ])
    def test_field_by_name(self, engine, path, expected):
        assert _content(engine, {"_previousStepOutput": self.PREV}, contentSource="previous", contentPath=path) == expected

    def test_the_steps_own_key_wins_over_a_field_of_the_same_name(self, engine):
        prev = {"extraction": {"mode": "a field called mode"}, "mode": "text"}
        assert _content(engine, {"_previousStepOutput": prev}, contentSource="previous", contentPath="mode") == "text"

    @pytest.mark.parametrize("prev", [PREV, {"response": "x"}, {}, {"extraction": None}, {"extraction": "text"}])
    def test_a_path_that_is_not_there_still_fails(self, engine, prev):
        with pytest.raises(ValueError, match="not found in previous step output"):
            _content(engine, {"_previousStepOutput": prev}, contentSource="previous", contentPath="Nope")


class TestWhatWorkedIsUnchanged:
    @pytest.mark.parametrize("ref", ["${v}", "v", "$v"])
    @pytest.mark.parametrize("value,expected", [
        ("plain", "plain"), ("", ""), ({"a": 1}, '{\n  "a": 1\n}'), ([1, 2], "[\n  1,\n  2\n]"), (5, "5"), (None, "null"),
    ])
    def test_a_whole_variable(self, engine, ref, value, expected):
        assert _content(engine, {"v": value}, contentSource="variable", contentVariable=ref) == expected

    def test_a_variable_whose_own_name_has_a_dot_wins(self, engine):
        v = {"a.b": "its own value", "a": {"b": "the field"}}
        assert _content(engine, v, contentSource="variable", contentVariable="a.b") == "its own value"

    def test_previous_and_direct(self, engine):
        v = {"_previousStepOutput": {"response": "hello", "data": {"text": "deep"}}, "name": "Week 48"}
        assert _content(engine, v, contentSource="previous", contentPath="response") == "hello"
        assert _content(engine, v, contentSource="previous", contentPath="data.text") == "deep"
        assert json.loads(_content(engine, v, contentSource="previous")) == v["_previousStepOutput"]
        assert _content(engine, v, contentSource="direct", content="Report ${name}") == "Report Week 48"


@pytest.mark.parametrize("operation", ["write", "append"])
def test_the_file_is_written(engine, tmp_path, operation):
    """The whole File step, as build 6 saved it."""
    target = tmp_path / "Week48_Summary.txt"
    node = {"id": "n6", "type": "File", "config": {
        "operation": operation, "filePath": "${summaryPath}", "contentSource": "variable",
        "contentVariable": "${reviewSummary.Summary}", "allowOverwrite": True, "overwrite": True, "encoding": "utf-8"}}
    r = engine._execute_file_node("e1", node, {"summaryPath": str(target), "reviewSummary": EXTRACTED})
    assert r["success"] is True, r
    assert target.read_text(encoding="utf-8").replace("\r\n", "\n").strip() == SUMMARY
