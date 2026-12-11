"""Scheduled workflow runs do not overlap (2026-12-10).

A scheduled run used to start whether or not the previous run of the same
workflow had finished. Now the scheduler asks for the run "unless one is in
progress" and the engine that runs workflows answers 'skipped' when one is.
The rule is a setting of each schedule, ON unless switched off, carried as the
job parameter "skip_if_running@<ScheduleId>" = "false" (no schema change, and
no parameter means ON, so older schedules get the rule with no data change).

Covers: the rule itself (schedule_overlap.py), the scheduler's request and its
handling of a skipped answer, the schedule routes (create / update / delete /
list / read one), and the executor's /api/workflow/run.
"""
import sys
import threading
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import schedule_overlap as so  # noqa: E402
from test_scheduler_target_reaper import _import_job_scheduler  # noqa: E402
from test_executor_service_health import executor  # noqa: E402,F401  (fixture)

js = _import_job_scheduler()


def _run(workflow_id, status="Running", started="2026-12-10T14:00:00", paused=False):
    return {"workflow_id": workflow_id, "workflow_name": "Acme intake", "status": status,
            "started_at": started, "paused": paused, "initiator": "scheduler"}


# -------------------------------------------------------------------- the rule

def test_a_run_of_the_same_workflow_is_found_whatever_the_id_type():
    active = {"e1": _run(7), "e2": _run(8)}
    assert so.running_execution(active, 7)["execution_id"] == "e1"
    assert so.running_execution(active, "7")["execution_id"] == "e1"     # scheduler sends an int, a page a string
    assert so.running_execution({"e1": _run("7")}, 7)["execution_id"] == "e1"
    assert so.running_execution(active, 9) is None
    assert so.running_execution({}, 7) is None
    assert so.running_execution(None, 7) is None                          # engine view unreadable


def test_a_run_that_has_ended_does_not_count():
    for ended in ("Completed", "Failed", "Cancelled"):
        assert so.running_execution({"e1": _run(7, status=ended)}, 7) is None
    # a state the engine may add later is treated as still open, not let through
    assert so.running_execution({"e1": _run(7, status="Queued")}, 7)["status"] == "Queued"


def test_a_paused_run_counts_unless_switched_off(monkeypatch):
    waiting = {"e1": _run(7, status="Paused", paused=True)}
    monkeypatch.delenv("SCHEDULE_SKIP_IF_PAUSED", raising=False)
    found = so.running_execution(waiting, 7)
    assert found["paused"] is True
    assert "paused or waiting for an approval" in so.skipped_message(found)
    monkeypatch.setenv("SCHEDULE_SKIP_IF_PAUSED", "false")
    assert so.running_execution(waiting, 7) is None
    # ... but a run that is really working still holds the schedule back
    assert so.running_execution({"e1": _run(7)}, 7)["execution_id"] == "e1"


def test_the_earliest_open_run_is_the_one_reported():
    active = {"late": _run(7, started="2026-12-10T16:00:00"), "early": _run(7, started="2026-12-10T14:00:00")}
    assert so.running_execution(active, 7)["execution_id"] == "early"


def test_the_history_sentence_says_what_is_running_and_for_how_long():
    found = so.running_execution({"e1": _run(7)}, 7)
    text = so.skipped_message(found, now=datetime(2026, 12, 10, 16, 5))
    assert text.startswith("Skipped: the previous run of this workflow is still in progress")
    assert "started 2026-12-10 14:00, 2 h 5 min ago" in text and "Execution e1" in text
    # an unreadable start time still gives a sentence
    assert "Skipped:" in so.skipped_message({"execution_id": "e9", "started_at": None})


def test_start_unless_running_starts_only_when_nothing_is_open():
    active, started = {}, []

    def start():
        started.append(1)
        active[f"e{len(started)}"] = _run(7)
        return f"e{len(started)}"

    assert so.start_unless_running(lambda: active, 7, start) == ("e1", None)
    execution_id, running = so.start_unless_running(lambda: active, 7, start)
    assert execution_id is None and running["execution_id"] == "e1" and started == [1]
    # another workflow is not held back
    assert so.start_unless_running(lambda: active, 8, lambda: "other")[0] == "other"


def test_an_unreadable_engine_starts_the_run_as_before():
    def broken():
        raise RuntimeError("no view")
    assert so.start_unless_running(broken, 7, lambda: "e1") == ("e1", None)
    assert so.start_unless_running(lambda: None, 7, lambda: "e2") == ("e2", None)


def test_two_starts_arriving_together_cannot_both_pass():
    active, results = {}, []
    gate = threading.Barrier(8)

    def start():
        active[f"e{len(active) + 1}"] = _run(7)
        return "started"

    def attempt():
        gate.wait()
        results.append(so.start_unless_running(lambda: active, 7, start)[0])

    threads = [threading.Thread(target=attempt) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("started") == 1 and len(active) == 1


def test_request_flag_reading():
    assert so.wants_skip(True) and so.wants_skip("true") and so.wants_skip("1")
    assert not so.wants_skip(False) and not so.wants_skip(None) and not so.wants_skip("false")


# --------------------------------------------------------------- the scheduler

def test_rule_is_on_unless_the_schedule_or_the_install_switched_it_off(monkeypatch):
    monkeypatch.delenv("SCHEDULE_SKIP_IF_RUNNING", raising=False)
    assert js.schedule_skips_if_running({}, 12) is True                    # a schedule made before the rule
    assert js.schedule_skips_if_running(None, 12) is True
    assert js.schedule_skips_if_running({"inputFolder": "C:\\in"}, 12) is True
    off = {"skip_if_running@12": "false"}
    assert js.schedule_skips_if_running(off, 12) is False
    assert js.schedule_skips_if_running(off, 13) is True                   # another schedule of the same job
    assert js.schedule_skips_if_running({"skip_if_running@12": "true"}, 12) is True
    assert js.schedule_skips_if_running({"skip_if_running@12": {"value": "false"}}, 12) is False
    monkeypatch.setenv("SCHEDULE_SKIP_IF_RUNNING", "false")                # whole install
    assert js.schedule_skips_if_running({}, 12) is False


def test_the_three_modules_use_the_same_parameter_name():
    import scheduler_routes as sr
    assert js.SCHEDULE_SKIP_PREFIX == sr._SCHEDULE_SKIP_PREFIX == so.SKIP_PREFIX
    assert so.REQUEST_FLAG == "skip_if_running"


class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


def _scheduler(monkeypatch, answer):
    svc = js.JobSchedulerService.__new__(js.JobSchedulerService)
    svc.api_base_url = "http://main"
    calls = {"records": [], "counts": 0, "last_run": 0, "sent": []}
    monkeypatch.setattr(svc, "_create_execution_record", lambda *a, **k: 1)
    monkeypatch.setattr(svc, "_update_execution_record",
                        lambda execution_id, status, result_message=None, error_details=None:
                        calls["records"].append((status, result_message)))
    monkeypatch.setattr(svc, "_increment_run_count", lambda *a, **k: calls.__setitem__("counts", calls["counts"] + 1))
    monkeypatch.setattr(svc, "_update_last_run_time",
                        lambda *a, **k: calls.__setitem__("last_run", calls["last_run"] + 1))
    monkeypatch.setattr(js.requests, "post",
                        lambda url, json=None, headers=None, **k: (calls["sent"].append(json), _Resp(answer))[1])
    return svc, calls


def _job(parameters):
    return {"scheduled_job_id": 4, "schedule_id": 12, "job_name": "w", "target_id": 7, "parameters": parameters}


def test_a_scheduled_run_asks_to_be_skipped_by_default(monkeypatch):
    monkeypatch.delenv("SCHEDULE_SKIP_IF_RUNNING", raising=False)
    svc, calls = _scheduler(monkeypatch, {"status": "success", "execution_id": "E1"})
    svc._execute_workflow_job(_job({"inputFolder": "C:\\in"}))
    assert calls["sent"][-1]["skip_if_running"] is True
    assert calls["sent"][-1]["variables"] == {"inputFolder": "C:\\in"}
    assert calls["records"][-1][0] == "completed" and calls["counts"] == 1 and calls["last_run"] == 1


def test_a_schedule_that_allows_overlap_does_not_ask_and_the_key_is_never_a_variable(monkeypatch):
    monkeypatch.delenv("SCHEDULE_SKIP_IF_RUNNING", raising=False)
    svc, calls = _scheduler(monkeypatch, {"status": "success", "execution_id": "E1"})
    svc._execute_workflow_job(_job({"skip_if_running@12": "false", "inputFolder": "C:\\in"}))
    assert "skip_if_running" not in calls["sent"][-1]
    assert calls["sent"][-1]["variables"] == {"inputFolder": "C:\\in"}
    svc._execute_workflow_job(_job({"skip_if_running@12": "false"}))
    assert "variables" not in calls["sent"][-1]                            # nothing left to pass


def test_the_install_switch_turns_the_rule_off_for_every_schedule(monkeypatch):
    monkeypatch.setenv("SCHEDULE_SKIP_IF_RUNNING", "false")
    svc, calls = _scheduler(monkeypatch, {"status": "success", "execution_id": "E1"})
    svc._execute_workflow_job(_job({}))
    assert "skip_if_running" not in calls["sent"][-1]


def test_a_skipped_answer_is_recorded_as_skipped_and_counts_as_no_run(monkeypatch):
    monkeypatch.delenv("SCHEDULE_SKIP_IF_RUNNING", raising=False)
    reason = "Skipped: the previous run of this workflow is still in progress (started 2026-12-10 14:00)."
    svc, calls = _scheduler(monkeypatch, {"status": "skipped", "message": reason})
    svc._execute_workflow_job(_job({}))
    assert calls["records"][-1] == ("skipped", reason)
    assert calls["counts"] == 0 and calls["last_run"] == 0                 # nothing ran


# ------------------------------------------------------------------ the routes

import scheduler_routes as sr  # noqa: E402
from flask import Flask  # noqa: E402
from test_schedule_zone_per_schedule import _Conn, _Cursor  # noqa: E402

_app = Flask(__name__)


def _param_statements(cur, verb):
    return [p for sql, p in cur.executed if sql.startswith(verb) and "ScheduledJobParameters" in sql]


def _post_schedule(monkeypatch, body):
    cur = _Cursor([("SELECT ScheduledJobId FROM ScheduledJobs", [(41,)])])
    monkeypatch.setattr(sr, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
    monkeypatch.setattr(sr, "_create_schedule", lambda c, job_id, data: 900)
    with _app.test_request_context("/x", method="POST", json=body):
        resp = sr.create_job_schedule_by_type.__wrapped__(7, "workflow")
    return resp[1], resp[0].get_json(), cur


def test_create_stores_nothing_for_the_default_and_a_row_when_switched_off(monkeypatch):
    status, data, cur = _post_schedule(monkeypatch, {"type": "interval", "interval_hours": 2})
    assert status == 201 and data["skip_if_running"] is True
    assert _param_statements(cur, "INSERT") == []                          # callers that never heard of it
    status, data, cur = _post_schedule(monkeypatch, {"type": "interval", "interval_hours": 2,
                                                     "skip_if_running": True})
    assert data["skip_if_running"] is True and _param_statements(cur, "INSERT") == []
    status, data, cur = _post_schedule(monkeypatch, {"type": "interval", "interval_hours": 2,
                                                     "skip_if_running": False})
    assert status == 201 and data["skip_if_running"] is False
    assert _param_statements(cur, "INSERT") == [(41, "skip_if_running@900", "false")]


def _put_schedule(monkeypatch, body):
    cur = _Cursor([("SELECT ScheduledJobId FROM ScheduledJobs", [(41,)]),
                   ("SELECT 1 FROM ScheduleDefinitions", [(1,)]),
                   ("SELECT ScheduleType FROM ScheduleDefinitions", [("interval",)])])
    monkeypatch.setattr(sr, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
    with _app.test_request_context("/x", method="PUT", json=body):
        sr.update_job_schedule_by_type.__wrapped__(7, "workflow", 900)
    return cur


def test_update_changes_the_setting_only_when_asked(monkeypatch):
    untouched = _put_schedule(monkeypatch, {"interval_hours": 3})
    assert not any("ScheduledJobParameters" in sql for sql, _ in untouched.executed)
    off = _put_schedule(monkeypatch, {"skip_if_running": False})
    assert _param_statements(off, "DELETE") == [(41, "skip_if_running@900")]
    assert _param_statements(off, "INSERT") == [(41, "skip_if_running@900", "false")]
    on = _put_schedule(monkeypatch, {"skip_if_running": True})             # back to the default: the row goes
    assert _param_statements(on, "DELETE") == [(41, "skip_if_running@900")]
    assert _param_statements(on, "INSERT") == []


def test_delete_removes_the_schedules_setting(monkeypatch):
    cur = _Cursor([("SELECT ScheduledJobId FROM ScheduledJobs", [(41,)]),
                   ("SELECT 1 FROM ScheduleDefinitions", [(1,)])])
    monkeypatch.setattr(sr, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
    with _app.test_request_context("/x", method="DELETE"):
        sr.delete_job_schedule_by_type.__wrapped__(7, "workflow", 900)
    assert (41, "skip_if_running@900") in _param_statements(cur, "DELETE")
    assert _param_statements(cur, "INSERT") == []


def test_list_reports_the_setting_and_the_last_skipped_run(monkeypatch):
    row = lambda sid: (41, "job", "workflow", 7, sid, "interval", None, None, 2, None, None,  # noqa: E731
                       None, None, None, None, None, None, 0, 1, "Acme intake", None)
    when = datetime(2026, 12, 10, 16, 0)
    cur = _Cursor([("FROM ScheduledJobs j", [row(900), row(901), row(902)]),
                   ("FROM ScheduleExecutionHistory", [(900, when, "skipped", "Skipped: still in progress."),
                                                      (901, when, "completed", "Workflow started successfully.")]),
                   ("FROM ScheduledJobParameters", [(41, "skip_if_running@901", "false"),
                                                    (41, "timezone@900", "America/Toronto")])])
    monkeypatch.setattr(sr, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
    with _app.test_request_context("/x"):
        by = {s["id"]: s for s in sr.get_all_schedules_by_type.__wrapped__("workflow").get_json()}
    assert by[900]["skip_if_running"] is True and by[902]["skip_if_running"] is True
    assert by[901]["skip_if_running"] is False
    assert by[900]["last_skip"] == {"time": when.isoformat(), "message": "Skipped: still in progress."}
    assert by[901]["last_skip"] is None and by[902]["last_skip"] is None   # last run started / never ran
    assert by[900]["timezone"] == "America/Toronto"                        # the zone is read as before


def test_a_history_read_that_fails_never_breaks_the_schedule_list(monkeypatch):
    row = (41, "job", "workflow", 7, 900, "interval", None, None, 2, None, None,
           None, None, None, None, None, None, 0, 1, "Acme intake", None)
    cur = _Cursor([("FROM ScheduledJobs j", [row])])
    monkeypatch.setattr(sr, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
    monkeypatch.setattr(sr, "_last_skips", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no table")))
    with _app.test_request_context("/x"):
        data = sr.get_all_schedules_by_type.__wrapped__("workflow").get_json()
    assert data[0]["id"] == 900 and data[0]["last_skip"] is None and data[0]["skip_if_running"] is True


def test_reading_one_schedule_reports_the_setting(monkeypatch):
    one = (900, "interval", None, None, 2, None, None, None, None, None, None, None, None, 0, 1)
    for stored, expected in (([], True), ([(41, "skip_if_running@900", "false")], False)):
        cur = _Cursor([("SELECT ScheduledJobId FROM ScheduledJobs", [(41,)]),
                       ("FROM ScheduleDefinitions s", [one]),
                       ("FROM ScheduledJobParameters", stored)])
        monkeypatch.setattr(sr, "get_db_connection", lambda cur=cur: _Conn(cur))
        monkeypatch.setattr(sr, "set_tenant_context", lambda c, t=None: None)
        with _app.test_request_context("/x"):
            data = sr.get_job_schedule_by_type.__wrapped__(7, "workflow", 900).get_json()
        assert data["skip_if_running"] is expected


def test_run_now_never_passes_the_setting_as_a_variable():
    assert sr._without_schedule_zones({"skip_if_running@9": "false", "timezone@9": "UTC", "a": 1}) == {"a": 1}


# ---------------------------------------------------------------- the executor

def _engine_that_records(executor_module):  # noqa: F811
    engine = executor_module.workflow_engine
    started = []

    def start_workflow(workflow_id, workflow_data, initiator, requested_by=None):
        execution_id = f"exec-{len(started) + 1}"
        started.append((workflow_id, initiator))
        engine._active_executions[execution_id] = {
            "workflow_id": workflow_id, "workflow_name": "Acme intake", "status": "Running",
            "started_at": datetime.now().isoformat(), "paused": False, "initiator": initiator}
        return execution_id

    engine.start_workflow = start_workflow
    return engine, started


def _post_run(executor_module, **extra):
    body = {"workflow_id": 7, "workflow_data": {"nodes": []}, "initiator": "scheduler"}
    body.update(extra)
    return executor_module.app.test_client().post("/api/workflow/run", json=body)


def test_executor_skips_a_scheduled_run_while_one_is_in_progress(executor):  # noqa: F811
    engine, started = _engine_that_records(executor)
    first = _post_run(executor, skip_if_running=True).get_json()
    assert first["status"] == "success" and first["execution_id"] == "exec-1"
    second = _post_run(executor, skip_if_running=True)
    body = second.get_json()
    assert second.status_code == 200 and body["status"] == "skipped"
    assert body["running_execution_id"] == "exec-1" and "still in progress" in body["message"]
    assert "execution_id" not in body and len(started) == 1                # nothing new was started
    # once that run has ended, the next scheduled run starts
    engine._active_executions.clear()
    assert _post_run(executor, skip_if_running=True).get_json()["execution_id"] == "exec-2"


def test_executor_starts_runs_that_did_not_ask_exactly_as_before(executor):  # noqa: F811
    engine, started = _engine_that_records(executor)
    assert _post_run(executor).get_json()["execution_id"] == "exec-1"
    # a person's run, an API call, a schedule with the rule off: all start alongside it
    assert _post_run(executor, initiator="api").get_json()["execution_id"] == "exec-2"
    assert _post_run(executor, skip_if_running=False).get_json()["execution_id"] == "exec-3"
    assert len(started) == 3


def test_executor_does_not_hold_back_another_workflow(executor):  # noqa: F811
    engine, started = _engine_that_records(executor)
    _post_run(executor, skip_if_running=True)
    other = _post_run(executor, workflow_id=8, skip_if_running=True).get_json()
    assert other["status"] == "success" and len(started) == 2
