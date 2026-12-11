"""Scheduled workflow runs do not overlap (2026-12-10).

A scheduled run used to start whether or not the previous run of the same
workflow had finished: the scheduler asks for the run and is answered
"started" at once, so it never knew the earlier run was still going. A run that
outlasted its interval was then joined by a second one working on the same
files. Now the scheduler asks for a run "unless one is in progress", and the
engine that runs workflows answers "skipped" when one is.

- The rule is a setting of each schedule, ON unless it was switched off. It is
  carried as the job parameter "skip_if_running@<ScheduleId>" = "false" (the
  same carrier as a schedule's cron zone, so no schema change); no parameter
  means ON, so schedules made before this release get the rule with no data
  change.
- Only a run the scheduler starts is affected. A run started by a person, an
  API call, an e-mail or a file drop starts as before.
- "In progress" is decided here, from the runs the engine holds in memory. It
  is never read from WorkflowExecutions rows: those stay 'Running' when a
  service stops in the middle of a run and would hold a schedule back for ever.
  After a restart the engine holds nothing, so the next scheduled run starts.
- Switches, both on unless set to false:
    SCHEDULE_SKIP_IF_RUNNING   false = no scheduled run is ever skipped
                               (read by the scheduler service)
    SCHEDULE_SKIP_IF_PAUSED    false = a run that is paused or waiting for an
                               approval does not hold back the next run
                               (read by the service that runs workflows)

This module has no imports of its own beyond the standard library: the main
app, the workflow executor and the tests all load it as is.
"""
import os
import threading
from datetime import datetime

# The request field the scheduler sends and both /api/workflow/run routes read.
REQUEST_FLAG = "skip_if_running"
# The per-schedule job parameter; job_scheduler.py and scheduler_routes.py each
# keep the same text (a test holds the three together).
SKIP_PREFIX = "skip_if_running@"

_OFF = {"false", "0", "no", "off"}
# A run in one of these states has ended; its entry is about to be removed.
# Anything else counts as in progress (a new engine state is not let through).
_ENDED = {"completed", "failed", "cancelled"}

# One scheduled start at a time, so two schedules of one workflow that fire in
# the same second cannot both find "nothing is running".
_start_lock = threading.Lock()


def _env_on(name):
    return str(os.getenv(name, "true")).strip().lower() not in _OFF


def paused_runs_count():
    """Whether a paused run (by a person, or waiting for an approval) holds
    back the next scheduled run. On unless SCHEDULE_SKIP_IF_PAUSED=false."""
    return _env_on("SCHEDULE_SKIP_IF_PAUSED")


def wants_skip(value):
    """The request field as a plain yes/no (JSON true, or the text 'true')."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def running_execution(active, workflow_id, count_paused=None):
    """The run of this workflow that is still in progress, or None.

    `active` is the engine's in-memory {execution_id: state}. When several
    runs of the workflow are open, the one that started first is returned.
    """
    if not isinstance(active, dict) or workflow_id is None:
        return None
    if count_paused is None:
        count_paused = paused_runs_count()
    wanted = str(workflow_id).strip()
    found = None
    for execution_id, state in active.items():
        if not isinstance(state, dict):
            continue
        if str(state.get("workflow_id")).strip() != wanted:
            continue
        status = str(state.get("status") or "").strip()
        if status.lower() in _ENDED:
            continue
        paused = bool(state.get("paused")) or status.lower() == "paused"
        if paused and not count_paused:
            continue
        run = {
            "execution_id": str(execution_id),
            "status": status or "Running",
            "paused": paused,
            "started_at": state.get("started_at"),
            "workflow_name": state.get("workflow_name"),
            "initiator": state.get("initiator"),
        }
        if found is None or str(run["started_at"] or "") < str(found["started_at"] or ""):
            found = run
    return found


def _elapsed_text(started_at, now=None):
    """'2 h 5 min' since an ISO start time, or '' when it cannot be read."""
    try:
        started = datetime.fromisoformat(str(started_at))
    except (TypeError, ValueError):
        return ""
    seconds = int(((now or datetime.now()) - started).total_seconds())
    if seconds < 0:
        return ""
    minutes = seconds // 60
    if minutes < 1:
        return "less than a minute"
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    if mins or not parts:
        parts.append(f"{mins} min")
    return " ".join(parts)


def skipped_message(running, now=None):
    """One sentence for the schedule's history: why this run did not start."""
    state = ("is paused or waiting for an approval" if running.get("paused")
             else "is still in progress")
    started = str(running.get("started_at") or "").replace("T", " ")[:16]
    elapsed = _elapsed_text(running.get("started_at"), now)
    since = ""
    if started:
        since = f" (started {started}" + (f", {elapsed} ago" if elapsed else "") + ")"
    return (f"Skipped: the previous run of this workflow {state}{since}. "
            f"Execution {running.get('execution_id')}. "
            "The schedule carries on at its next time.")


def start_unless_running(read_active, workflow_id, start):
    """Start a run unless a run of the same workflow is in progress.

    `read_active` returns the engine's in-memory runs and `start` starts the
    run and returns its execution id. Answers (execution_id, None) when the run
    was started and (None, running) when it was not. When the engine's runs
    cannot be read the run is started, as it always was before this rule.
    """
    with _start_lock:
        try:
            active = read_active()
        except Exception:
            active = None
        running = running_execution(active, workflow_id)
        if running is not None:
            return None, running
        return start(), None
