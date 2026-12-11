import os
import sys
import time
import json
import hashlib
import logging
import argparse
import pyodbc
import traceback
from datetime import datetime, timedelta, timezone
import importlib
import threading
import uuid
import signal
import subprocess
import requests
from typing import Dict, List, Any, Optional, Union, Tuple
import decimal

# Import APScheduler
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.executors.pool import ThreadPoolExecutor, ProcessPoolExecutor
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from CommonUtils import get_db_connection_string, get_base_url, safe_log_string, rotate_logs_on_startup, get_log_path
from config import JOB_SCHEDULER_TIMEZONE

# Per-schedule timezone support: turn a canonical zone string (carried as the job's "timezone"
# parameter) into a tzinfo for the cron trigger so it fires at the user's local wall-clock,
# DST-aware. Soft import - if unavailable, schedules simply fire in JOB_SCHEDULER_TIMEZONE (UTC),
# the prior behavior.
try:
    from schedule_tz import to_tzinfo as _tz_to_tzinfo
except Exception:  # pragma: no cover
    _tz_to_tzinfo = lambda _name: None

# Standard-crontab day-of-week -> day NAMES before the trigger is built.
# APScheduler's CronTrigger day_of_week is 0=MONDAY and from_crontab does NOT
# remap standard crontab's 0=SUNDAY numbering, so a stored '0 9 * * 1-5'
# ("weekdays") fired Tue-Sat - nine live schedules were a day late, including
# weekday-named automations executing on a Saturday (root-caused 2026-08-15,
# see cron_dow.py). Names mean the same days under both conventions. Same soft
# import as schedule_tz above: a missing module can never break scheduling -
# it just reverts to the prior (shifted) behavior.
try:
    from cron_dow import normalize_cron_dow as _normalize_cron_dow
except Exception:  # pragma: no cover
    _normalize_cron_dow = lambda expr: expr


# Per-SCHEDULE zone (2026-10-09). Job parameters are shared by every schedule of
# a job, and the Workflow Monitor keeps ONE job per workflow — so a job-level
# "timezone" would also move that workflow's existing schedules. A cron
# schedule's own zone is carried as the job parameter "timezone@<ScheduleId>"
# and wins over the job-level "timezone"; schedules without one fire exactly as
# before (job zone, else JOB_SCHEDULER_TIMEZONE / UTC).
SCHEDULE_TZ_PREFIX = "timezone@"


def schedule_timezone(params, schedule_id) -> str:
    """The zone a schedule's cron fires in: its own "timezone@<id>" parameter,
    else the job's "timezone", else '' (the engine default)."""
    if not isinstance(params, dict):
        return ""
    own = params.get(f"{SCHEDULE_TZ_PREFIX}{schedule_id}")
    return str(own or params.get("timezone") or "").strip()


# Scheduled workflow runs do not overlap (2026-12-10, see schedule_overlap.py).
# The rule is a setting of each schedule, ON unless switched off, carried the
# same way as the zone: job parameter "skip_if_running@<ScheduleId>" = "false".
# No parameter = ON, so schedules made before the rule get it with no data
# change. SCHEDULE_SKIP_IF_RUNNING=false turns the rule off for every schedule.
SCHEDULE_SKIP_PREFIX = "skip_if_running@"
_SKIP_OFF_VALUES = {"false", "0", "no", "off"}


def schedule_skips_if_running(params, schedule_id) -> bool:
    """Whether this schedule's run is skipped while a run of its workflow is
    still in progress: yes, unless the install or the schedule switched it off."""
    if str(os.getenv("SCHEDULE_SKIP_IF_RUNNING", "true")).strip().lower() in _SKIP_OFF_VALUES:
        return False
    if not isinstance(params, dict):
        return True
    own = params.get(f"{SCHEDULE_SKIP_PREFIX}{schedule_id}")
    if isinstance(own, dict):
        own = own.get("value")
    if own is None:
        return True
    if isinstance(own, bool):
        return own
    return str(own).strip().lower() not in _SKIP_OFF_VALUES


def workflow_run_variables(params):
    """Job parameters a scheduled WORKFLOW run receives as variables: all of
    them except the scheduler's own per-schedule keys (zone, overlap rule)."""
    if not isinstance(params, dict):
        return {}
    return {k: v for k, v in params.items()
            if not str(k).startswith((SCHEDULE_TZ_PREFIX, SCHEDULE_SKIP_PREFIX))}


def _as_utc_aware(dt):
    """ScheduleDefinitions StartDate/EndDate arrive NAIVE, in UTC
    (JOB_SCHEDULER_TIMEZONE). APScheduler compares trigger bounds with
    tz-aware fire times, so a naive bound raises TypeError at add_job."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

rotate_logs_on_startup(log_file=os.getenv('JOB_SCHEDULER_SERVICE_LOG', get_log_path('job_scheduler_service_log.txt')))

# Configure logging — reconfigure stdout for UTF-8 on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.getenv('JOB_SCHEDULER_SERVICE_LOG', get_log_path('job_scheduler_service_log.txt')), encoding='utf-8')
    ]
)
logger = logging.getLogger("JobSchedulerService")


# Get DB connection string from environment or config
DEFAULT_CONNECTION_STRING = get_db_connection_string()
DEFAULT_API_BASE_URL = get_base_url()

class JobSchedulerService:
    """
    Service that manages the scheduling and execution of jobs.
    This includes document processor jobs, agent jobs, and workflow jobs.
    """
    
    def __init__(
        self,
        db_connection_string: str,
        api_base_url: str,
        tenant_id: Optional[str] = None,
        poll_interval: int = 60,
        thread_pool_size: int = 20,
        process_pool_size: int = 5
    ):
        """
        Initialize the job scheduler service.
        
        Args:
            db_connection_string: SQL Server connection string
            api_base_url: Base URL for the application API
            tenant_id: Optional tenant ID for multi-tenant environments
            poll_interval: How often to check for new/modified jobs in seconds
            thread_pool_size: Size of the thread pool for job execution
            process_pool_size: Size of the process pool for job execution
        """
        self.db_connection_string = db_connection_string
        self.api_base_url = api_base_url.rstrip('/')
        self.tenant_id = tenant_id
        self.poll_interval = poll_interval
        self.thread_pool_size = thread_pool_size
        self.process_pool_size = process_pool_size
        
        self.is_running = False
        # Delta-reload state (james approved 2026-08-19): per-job definition
        # fingerprints so the 60s sync only touches jobs that actually CHANGED.
        # Before this, every poll ran reschedule+modify+a next-run UPDATE for
        # every job (67 jobs = ~200 needless ops/min), and the resulting
        # lock/CPU window intermittently stalled /api/scheduler/* calls past
        # 30s (broke packs 15 & 20 on 2026-08-19). Keyed by apscheduler_job_id;
        # empty after restart, so the first poll registers everything exactly
        # as before.
        self._job_fingerprints = {}
        self._last_written_next_run = {}   # schedule_id -> last persisted value
        # Stale one-time (date) schedules whose run time is long past: APScheduler
        # drops them on add (misfire grace 60s), the next poll finds them absent
        # and re-adds — 21 jobs were thrashing this way every minute, with
        # misfire warnings. Keyed by apscheduler_job_id -> fingerprint, so
        # EDITING the schedule (new date) changes the fingerprint and re-adds.
        self._expired_onetime = {}
        # apscheduler_job_id -> last registration error, so a schedule that
        # keeps failing is logged once (not every 60s poll) and skipped.
        self._sync_row_errors = {}
        self.scheduler = None
        self.job_types = {
            'document': self._execute_document_job,
            'agent': self._execute_agent_job,
            'workflow': self._execute_workflow_job,
            'command_center': self._execute_command_center_job,
            'portal_workflow': self._execute_portal_workflow_job,
            'automation': self._execute_automation_job,
        }
        # The Agent (agent_service :5111) headless sessions — flag-gated so the
        # engine's behavior is byte-identical unless explicitly enabled.
        if os.getenv('AGENT_SESSION_JOBS_ENABLED', 'false').lower() == 'true':
            self.job_types['agent_session'] = self._execute_agent_session_job
            # Views v2.1: deterministic dashboard-cache refresh (zero LLM);
            # same flag — both are The Agent service's job family.
            self.job_types['view_refresh'] = self._execute_view_refresh_job
            # "Email me this dashboard every weekday at 9am" — refreshes the
            # view AND mails it. Same job family, same flag.
            self.job_types['view_email'] = self._execute_view_email_job

        print('API Base URL:', self.api_base_url)
        
        # Connect to database
        self._connect_db()
        
        # Initialize the scheduler
        self._init_scheduler()
        
    def _connect_db(self):
        """Probe the SQL Server database so startup fails fast on a bad
        connection string. Individual operations open their own short-lived
        connections via _db_cursor() — see below."""
        try:
            conn = pyodbc.connect(self.db_connection_string)
            conn.close()
            logger.info("Connected to SQL Server database")
        except Exception as e:
            logger.error(f"Failed to connect to SQL database: {str(e)}")
            raise

    def _db_cursor(self):
        """Open a fresh connection + cursor (tenant context set) for one DB
        operation. The caller commits on the returned connection and closes it
        in a finally block.

        APScheduler executor threads run job callbacks concurrently with each
        other and with the sync loop; a single shared pyodbc connection cannot
        serve two statements at once ('Connection is busy with results for
        another command'), which silently lost execution records, run counters,
        and last/next-run stamps whenever two jobs fired in the same instant
        (observed 2026-08-30: a one-time document job fired on time, every DB
        write collided, and the schedule re-fired/misfired forever after).
        """
        conn = pyodbc.connect(self.db_connection_string)
        try:
            cursor = conn.cursor()
            if self.tenant_id:
                cursor.execute("EXEC tenant.sp_setTenantContext ?", self.tenant_id)
            return conn, cursor
        except Exception:
            conn.close()
            raise
            
    def _init_scheduler(self):
        """Initialize the APScheduler"""
        try:
            # Configure the scheduler
            jobstores = {
                #'default': SQLAlchemyJobStore(url=f'sqlite:///scheduler_jobs.sqlite')
                'default': MemoryJobStore()
            }
            
            executors = {
                'default': ThreadPoolExecutor(self.thread_pool_size),
                'processpool': ProcessPoolExecutor(self.process_pool_size)
            }
            
            job_defaults = {
                'coalesce': True,
                'max_instances': 3,
                'misfire_grace_time': 60
            }
            
            # Create the scheduler
            self.scheduler = BackgroundScheduler(
                jobstores=jobstores,
                executors=executors,
                job_defaults=job_defaults
            )
            
            logger.info("APScheduler initialized")
        except Exception as e:
            logger.error(f"Failed to initialize scheduler: {str(e)}")
            raise
    
    def start(self):
        """Start the scheduler service"""
        if self.is_running:
            logger.warning("Scheduler service is already running")
            return
            
        self.is_running = True
        logger.info("Starting job scheduler service")
        
        try:
            # Start the APScheduler
            self.scheduler.start()
            logger.info("APScheduler started")
            
            # Add a recurring job to check for new/updated schedules in the database
            self.scheduler.add_job(
                self._update_schedules_from_db,
                'interval',
                seconds=self.poll_interval,
                id='update_schedules',
                replace_existing=True
            )
            
            # Wait for termination signal
            while self.is_running:
                time.sleep(1)
                
        except KeyboardInterrupt:
            logger.info("Keyboard interrupt received, shutting down...")
        except Exception as e:
            logger.error(f"Error in scheduler service: {str(e)}")
            logger.error(traceback.format_exc())
        finally:
            self.stop()
    
    def stop(self):
        """Stop the scheduler service"""
        logger.info("Stopping job scheduler service")
        self.is_running = False
        
        # Shutdown the scheduler
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown()
            logger.info("APScheduler stopped")
            
        logger.info("Job scheduler service stopped")

    # JobType -> (target table, id column) for the target-existence reaper.
    # ONLY types whose TargetId provably keys the listed table belong here:
    # portal_workflow targets a slug carried in its parameters and automation
    # resolves a GUID from its parameters, so neither can be existence-checked
    # by TargetId. Unlisted types are NEVER reaped (fail-open).
    # document: TargetId is DocumentJobs.JobID — the exact row
    # /api/scheduler/execute_document_job/<TargetId> looks up (404 when it is
    # missing). The legacy /api/scheduler/jobs/<id>/schedules route mints a
    # 'Document Job <id>' row for ANY id, so callers passing a workflow id or a
    # ScheduledJobId left phantom document jobs 404-ing every interval.
    # Soft-deleted document jobs (IsActive=0) keep their row: never reaped.
    REAPABLE_TARGET_TABLES = {
        'workflow': ('[dbo].[Workflows]', 'id'),
        'document': ('[dbo].[DocumentJobs]', 'JobID'),
    }

    def _reap_orphaned_target_jobs(self, conn):
        """Remove scheduler jobs whose target row no longer exists.

        TargetId is polymorphic (workflow/document/agent/... depending on
        JobType), so the DB cannot enforce a foreign key on it and deleting a
        target leaves its schedules firing forever (observed: schedules for
        deleted workflows 404-ing every 5 minutes for months). Deleting the
        ScheduledJobs row cascades to definitions, parameters and history.

        The existence check is against the DATABASE, never a call result — a
        transient HTTP failure must never delete a schedule.

        JOB_REAPER_MODE governs behavior: 'delete' (default) removes the
        orphaned jobs; 'report' only logs what WOULD be removed (once per job
        per process) — the staging mode used to vet a fleet before arming.
        """
        act = os.getenv('JOB_REAPER_MODE', 'delete').strip().lower() != 'report'
        if not hasattr(self, '_reaper_reported'):
            self._reaper_reported = set()
        for job_type, (table, id_col) in self.REAPABLE_TARGET_TABLES.items():
            try:
                cursor = conn.cursor()
                cursor.execute(f"""
                    SELECT j.ScheduledJobId, j.JobName, j.TargetId, s.ScheduleId
                    FROM ScheduledJobs j
                    LEFT JOIN ScheduleDefinitions s ON s.ScheduledJobId = j.ScheduledJobId
                    LEFT JOIN {table} t ON t.{id_col} = j.TargetId
                    WHERE j.JobType = ? AND t.{id_col} IS NULL
                """, job_type)
                orphans = {}
                for job_id, job_name, target_id, schedule_id in cursor.fetchall():
                    entry = orphans.setdefault(job_id, {'name': job_name, 'target': target_id, 'schedules': []})
                    if schedule_id is not None:
                        entry['schedules'].append(schedule_id)
                for job_id, info in orphans.items():
                    if not act:
                        if job_id not in self._reaper_reported:
                            self._reaper_reported.add(job_id)
                            logger.warning(
                                f"Reaper (report mode): scheduler job {job_id} '{info['name']}' "
                                f"({job_type}) targets {info['target']} which no longer exists — "
                                f"{len(info['schedules'])} schedule(s); set JOB_REAPER_MODE=delete to remove")
                        continue
                    for schedule_id in info['schedules']:
                        aps_id = f"{job_type}_{job_id}_{schedule_id}"
                        try:
                            if self.scheduler.get_job(aps_id):
                                self.scheduler.remove_job(aps_id)
                        except Exception:
                            pass
                        self._forget_job(aps_id, schedule_id)
                    cursor.execute("DELETE FROM ScheduledJobs WHERE ScheduledJobId = ?", job_id)
                    logger.warning(
                        f"Reaped scheduler job {job_id} '{info['name']}' ({job_type}): "
                        f"target {info['target']} no longer exists — removed "
                        f"{len(info['schedules'])} schedule(s)")
                if act and orphans:
                    conn.commit()
                cursor.close()
            except Exception as reap_err:
                logger.error(f"Error reaping orphaned {job_type} jobs: {reap_err}")

    def _update_schedules_from_db(self):
        """
        Poll the database for new or updated schedules and update the scheduler accordingly.
        This runs periodically to keep the scheduler in sync with the database.
        """
        conn = None
        try:
            # One fresh connection for this poll pass (concurrency-safe: job
            # callbacks use their own connections via _db_cursor)
            conn, cursor = self._db_cursor()

            # Self-heal: drop scheduler jobs whose target was deleted, BEFORE
            # the registration pass below can re-add their schedules.
            self._reap_orphaned_target_jobs(conn)

            # Get all active scheduled jobs and their definitions
            query = """
            SELECT j.ScheduledJobId, j.JobName, j.JobType, j.TargetId, j.Description,
                   s.ScheduleId, s.ScheduleType, 
                   s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
                   s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.MaxRuns, s.CurrentRuns, s.IsActive
            FROM ScheduledJobs j
            JOIN ScheduleDefinitions s ON j.ScheduledJobId = s.ScheduledJobId
            WHERE j.IsActive = 1 AND s.IsActive = 1
            """
            
            cursor.execute(query)

            # One query for every job's parameters (was one SELECT per job
            # per poll) — also feeds the definition fingerprints below.
            all_params = self._get_all_job_parameters()

            # Process each schedule
            for row in cursor.fetchall():
                try:
                    job_id = row[0]
                    job_name = row[1]
                    job_type = row[2]
                    target_id = row[3]
                    description = row[4]
                    schedule_id = row[5]
                    schedule_type = row[6]
                    interval_seconds = row[7]
                    interval_minutes = row[8]
                    interval_hours = row[9]
                    interval_days = row[10]
                    interval_weeks = row[11]
                    cron_expression = row[12]
                    start_date = row[13]
                    end_date = row[14]
                    next_run_time = row[15]
                    max_runs = row[16]
                    current_runs = row[17]
                    is_active = row[18]
                
                    # Create a unique ID for this schedule in APScheduler
                    apscheduler_job_id = f"{job_type}_{job_id}_{schedule_id}"
                
                    # Check if this job already exists in the scheduler
                    existing_job = self.scheduler.get_job(apscheduler_job_id)
                
                    # If the job exists and is not active, remove it
                    if existing_job and not is_active:
                        self.scheduler.remove_job(apscheduler_job_id)
                        self._forget_job(apscheduler_job_id, schedule_id)
                        logger.info(f"Removed inactive job: {apscheduler_job_id}")
                        continue

                    # If the job has reached its maximum runs, mark it as inactive
                    if max_runs is not None and current_runs >= max_runs:
                        self._update_schedule_status(schedule_id, is_active=False)
                        if existing_job:
                            self.scheduler.remove_job(apscheduler_job_id)
                        self._forget_job(apscheduler_job_id, schedule_id)
                        logger.info(f"Job {apscheduler_job_id} has reached maximum runs ({max_runs}), marked as inactive")
                        continue

                    # ── Delta-reload skip ──────────────────────────────────────
                    # Unchanged definition + already registered = nothing to do.
                    # Persist next-run only if it moved (it does after each fire).
                    # This is the line that turns 67 reschedules/minute into zero
                    # on a quiet fleet.
                    _params_for_fp = all_params.get(job_id, {})
                    _fp = self._definition_fingerprint(
                        job_name, job_type, target_id, description, schedule_type,
                        interval_seconds, interval_minutes, interval_hours,
                        interval_days, interval_weeks, cron_expression,
                        start_date, end_date, _params_for_fp)
                    if existing_job and self._job_fingerprints.get(apscheduler_job_id) == _fp:
                        self._persist_next_run_if_changed(schedule_id, apscheduler_job_id)
                        continue

                    # Stale one-time schedule: run time >1h past means APScheduler
                    # would drop it unrun anyway (grace is 60s) — adding it again
                    # every poll is pure thrash + misfire noise. Cached by
                    # fingerprint: editing the schedule to a new date re-adds.
                    if schedule_type == 'date' and not existing_job:
                        if self._expired_onetime.get(apscheduler_job_id) == _fp:
                            continue
                        try:
                            if start_date is not None and \
                                    start_date < datetime.utcnow() - timedelta(hours=1):
                                self._expired_onetime[apscheduler_job_id] = _fp
                                logger.info(
                                    f"One-time schedule {apscheduler_job_id} run time "
                                    f"{start_date} is long past — parking (edit the "
                                    f"schedule to reactivate).")
                                continue
                        except TypeError:
                            pass   # tz-aware/naive mismatch: fall through, add as before

                    # For one-time jobs, check if there's already a pending execution
                    if schedule_type == 'date':
                        cursor.execute("""
                        SELECT COUNT(*) 
                        FROM ScheduleExecutionHistory 
                        WHERE ScheduleId = ? 
                        AND Status = 'pending'
                        """, schedule_id)
                        pending_count = cursor.fetchone()[0]
                        if pending_count > 0:
                            logger.info(f"One-time job {apscheduler_job_id} already has a pending execution, skipping")
                            continue
                
                    # Skip if job type is not supported
                    if job_type not in self.job_types:
                        logger.warning(f"Unsupported job type: {job_type}")
                        continue
                
                    # Get job parameters first - they carry the optional zone (canonical IANA
                    # name or 'UTC+HH:MM' offset) the cron trigger fires in: this schedule's
                    # own "timezone@<id>", else the job's "timezone".
                    params = self._get_job_parameters(job_id)
                    tz_name = schedule_timezone(params, schedule_id)

                    # Create or update the job in the scheduler
                    trigger = self._create_trigger(
                        schedule_type,
                        interval_seconds, interval_minutes, interval_hours, interval_days, interval_weeks,
                        cron_expression, start_date, end_date,
                        tz_name=tz_name
                    )

                    if trigger:
                        job_func = self.job_types[job_type]

                        # Job data to pass to the executor
                        job_data = {
                            'scheduled_job_id': job_id,
                            'schedule_id': schedule_id,
                            'job_name': job_name,
                            'job_type': job_type,
                            'target_id': target_id,
                            'description': description,
                            'parameters': params
                        }
                    
                        # Add or update the job in the scheduler
                        if existing_job:
                            # Update existing job — reached ONLY when the
                            # definition fingerprint changed (delta-reload skip
                            # above), so this log line now means a real change.
                            self.scheduler.reschedule_job(
                                apscheduler_job_id,
                                trigger=trigger
                            )
                            self.scheduler.modify_job(
                                apscheduler_job_id,
                                args=[job_data]
                            )
                            logger.info(f"Updated job in scheduler: {apscheduler_job_id}")
                        else:
                            # Add new job
                            self.scheduler.add_job(
                                job_func,
                                trigger=trigger,
                                id=apscheduler_job_id,
                                args=[job_data],
                                replace_existing=True
                            )
                            logger.info(f"Added new job to scheduler: {apscheduler_job_id}")

                        self._job_fingerprints[apscheduler_job_id] = _fp
                        self._sync_row_errors.pop(apscheduler_job_id, None)

                        # Persist the engine's computed next fire time so the panel/API can show
                        # "next run" (the DB NextRunTime is otherwise only its initial value).
                        # Write-through cache: only lands a SQL UPDATE when the value moved.
                        self._persist_next_run_if_changed(schedule_id, apscheduler_job_id)
                except Exception as row_err:
                    # One bad schedule must never block the rest. Before this,
                    # an exception here aborted the whole poll: every schedule
                    # after it never registered, and the inactive/orphan
                    # removal passes below never ran. Logged once per distinct
                    # error, not every 60s.
                    _sid = f"{row[2]}_{row[0]}_{row[5]}"
                    _msg = f"{type(row_err).__name__}: {row_err}"
                    if self._sync_row_errors.get(_sid) != _msg:
                        self._sync_row_errors[_sid] = _msg
                        logger.error(f"Schedule {_sid} could not be registered - "
                                     f"skipped, other schedules continue: {_msg}")
                        logger.error(traceback.format_exc())

            # Get deactivated schedules to remove
            inactive_query = """
            SELECT j.JobType, j.ScheduledJobId, s.ScheduleId
            FROM ScheduledJobs j
            JOIN ScheduleDefinitions s ON j.ScheduledJobId = s.ScheduledJobId
            WHERE s.IsActive = 0 
            """
            
            cursor.execute(inactive_query)
            
            # Remove inactive schedules from APScheduler
            for row in cursor.fetchall():
                job_type = row[0]
                job_id = row[1]
                schedule_id = row[2]
                
                apscheduler_job_id = f"{job_type}_{job_id}_{schedule_id}"
                
                # Check if this job exists in the scheduler and remove it
                existing_job = self.scheduler.get_job(apscheduler_job_id)
                if existing_job:
                    self.scheduler.remove_job(apscheduler_job_id)
                    self._forget_job(apscheduler_job_id, schedule_id)
                    logger.info(f"Removed inactive schedule from scheduler: {apscheduler_job_id}")
            
            # ── Orphan cleanup: remove APScheduler jobs with no matching DB record ──
            # This handles the case where a schedule was deleted from the DB
            # but the APScheduler job was still running in memory.
            try:
                # Get all active schedule IDs from the DB (pattern: {type}_{jobid}_{scheduleid})
                cursor2 = conn.cursor()
                cursor2.execute("""
                    SELECT j.JobType, j.ScheduledJobId, s.ScheduleId
                    FROM ScheduledJobs j
                    JOIN ScheduleDefinitions s ON j.ScheduledJobId = s.ScheduledJobId
                """)
                valid_job_ids = set()
                for row in cursor2.fetchall():
                    valid_job_ids.add(f"{row[0]}_{row[1]}_{row[2]}")
                cursor2.close()
                
                # Check all APScheduler jobs against valid DB records
                all_scheduler_jobs = self.scheduler.get_jobs()
                for job in all_scheduler_jobs:
                    # Skip the internal sync job itself
                    if job.id == 'update_schedules':
                        continue
                    # If this job ID doesn't match any DB record, it's orphaned
                    if job.id not in valid_job_ids:
                        self.scheduler.remove_job(job.id)
                        self._forget_job(job.id)
                        logger.info(f"Removed orphaned APScheduler job (no DB record): {job.id}")
            except Exception as orphan_err:
                logger.warning(f"Error during orphan cleanup: {orphan_err}")

            cursor.close()

        except Exception as e:
            logger.error(f"Error updating schedules from database: {str(e)}")
            logger.error(traceback.format_exc())
        finally:
            if conn:
                conn.close()
    
    def _create_trigger(
        self, 
        schedule_type: str,
        interval_seconds: Optional[int] = None,
        interval_minutes: Optional[int] = None,
        interval_hours: Optional[int] = None,
        interval_days: Optional[int] = None,
        interval_weeks: Optional[int] = None,
        cron_expression: Optional[str] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        tz_name: Optional[str] = None
    ):
        """
        Create an APScheduler trigger based on schedule parameters.

        Args:
            schedule_type: Type of schedule ('interval', 'cron', 'date')
            interval_*: Interval parameters for 'interval' schedules
            cron_expression: Cron expression for 'cron' schedules
            start_date: Start date for all schedules
            end_date: End date for all schedules
            tz_name: Optional canonical timezone (IANA name or 'UTC+HH:MM') for CRON schedules,
                so a 'daily at 9am' fires at 9am in the user's zone (DST-aware). Falls back to
                JOB_SCHEDULER_TIMEZONE (UTC). Ignored for interval/date triggers, whose StartDate
                is stored in UTC.

        Returns:
            APScheduler trigger object
        """
        try:
            # Log UTC times for debugging
            if start_date:
                logger.info(f"Creating trigger with UTC start_date: {start_date}")
            if end_date:
                logger.info(f"Creating trigger with UTC end_date: {end_date}")
                
            if schedule_type == 'interval':
                # Create interval trigger
                interval_kwargs = {}
                
                if interval_seconds:
                    interval_kwargs['seconds'] = interval_seconds
                if interval_minutes:
                    interval_kwargs['minutes'] = interval_minutes
                if interval_hours:
                    interval_kwargs['hours'] = interval_hours
                if interval_days:
                    interval_kwargs['days'] = interval_days
                if interval_weeks:
                    interval_kwargs['weeks'] = interval_weeks
                
                if not interval_kwargs:
                    logger.warning(f"No interval specified for interval schedule")
                    return None
                
                trigger = IntervalTrigger(
                    **interval_kwargs,
                    start_date=start_date,
                    end_date=end_date,
                    timezone=JOB_SCHEDULER_TIMEZONE
                )
                
            elif schedule_type == 'cron':
                # Create cron trigger
                if not cron_expression:
                    logger.warning(f"No cron expression specified for cron schedule")
                    return None
                
                # Fire the cron in the schedule's own timezone when one was supplied (DST-aware),
                # else the global default (UTC). to_tzinfo() returns None for empty/invalid names,
                # so a bad value can never break scheduling - it just falls back to UTC.
                _tz_obj = _tz_to_tzinfo(tz_name)
                _cron_tz = _tz_obj or JOB_SCHEDULER_TIMEZONE
                if tz_name and _tz_obj is not None:
                    logger.info(f"Cron schedule using timezone: {tz_name}")
                # Numeric day-of-week -> names so the stored STANDARD-crontab
                # expression fires on the days its author meant (0=Sunday).
                # Logged whenever it changes anything so the shift is visible
                # in the engine log.
                _cron_norm = _normalize_cron_dow(cron_expression)
                if _cron_norm != cron_expression:
                    logger.info(f"cron day-of-week normalized: "
                                f"'{cron_expression}' -> '{_cron_norm}' "
                                f"(standard crontab: 0=Sunday)")
                trigger = CronTrigger.from_crontab(
                    _cron_norm,
                    timezone=_cron_tz
                )
                # Assigning bounds AFTER construction skips CronTrigger's own
                # convert_to_datetime(), so the DB's naive-UTC dates must be made
                # aware here. Left naive, add_job raised "can't compare
                # offset-naive and offset-aware datetimes" and aborted the whole
                # sync poll: from 2026-09-06 one bounded cron (end date) kept
                # every later schedule from ever registering.
                if start_date:
                    trigger.start_date = _as_utc_aware(start_date)
                if end_date:
                    trigger.end_date = _as_utc_aware(end_date)
                
            elif schedule_type == 'date':
                # Create date trigger (one-time execution)
                if not start_date:
                    logger.warning(f"No start date specified for date schedule")
                    return None
                
                trigger = DateTrigger(
                    run_date=start_date,
                    timezone=JOB_SCHEDULER_TIMEZONE
                )
                
            else:
                logger.warning(f"Unsupported schedule type: {schedule_type}")
                return None
            
            return trigger
            
        except Exception as e:
            logger.error(f"Error creating trigger: {str(e)}")
            return None
    
    def _get_all_job_parameters(self) -> Dict[int, Dict[str, Any]]:
        """All jobs' parameters in ONE query, keyed by ScheduledJobId — the
        per-job variant cost one SELECT per job per poll. Same type coercion
        as _get_job_parameters."""
        out: Dict[int, Dict[str, Any]] = {}
        conn = None
        try:
            conn, cursor = self._db_cursor()
            cursor.execute("""
                SELECT ScheduledJobId, ParameterName, ParameterValue, ParameterType
                FROM ScheduledJobParameters
            """)
            for job_id, name, value, ptype in cursor.fetchall():
                if ptype == 'int':
                    value = int(value) if value else None
                elif ptype == 'float':
                    value = float(value) if value else None
                elif ptype == 'bool':
                    value = value.lower() in ('true', '1', 'yes') if value else False
                elif ptype == 'json':
                    value = json.loads(value) if value else None
                out.setdefault(job_id, {})[name] = value
            cursor.close()
        except Exception as e:
            logger.error(f"Error getting all job parameters: {str(e)}")
        finally:
            if conn:
                conn.close()
        return out

    @staticmethod
    def _definition_fingerprint(job_name, job_type, target_id, description,
                                schedule_type, interval_seconds, interval_minutes,
                                interval_hours, interval_days, interval_weeks,
                                cron_expression, start_date, end_date,
                                params) -> str:
        """Stable hash of EVERY field the sync loop feeds into the trigger or
        job_data. If none of these changed, reschedule/modify would rebuild an
        identical job — so the loop skips it. Deliberately EXCLUDES
        NextRunTime/CurrentRuns (they change on every fire, not on definition
        edits) and IsActive/MaxRuns (their branches run before the skip)."""
        try:
            blob = json.dumps([job_name, job_type, target_id, description,
                               schedule_type, interval_seconds, interval_minutes,
                               interval_hours, interval_days, interval_weeks,
                               cron_expression, str(start_date), str(end_date),
                               params],
                              sort_keys=True, default=str)
        except Exception:
            return f"unhashable-{datetime.utcnow().isoformat()}"   # fail open: resync
        return hashlib.sha256(blob.encode('utf-8')).hexdigest()

    def _persist_next_run_if_changed(self, schedule_id: int, apscheduler_job_id: str):
        """Write NextRunTime only when the computed value moved — after a fire
        or a reschedule. The unconditional per-poll UPDATE was most of the
        sync's write load."""
        try:
            _ap_job = self.scheduler.get_job(apscheduler_job_id)
            nrt = getattr(_ap_job, 'next_run_time', None) if _ap_job else None
            if self._last_written_next_run.get(schedule_id) == nrt:
                return
            self._update_next_run_time(schedule_id, nrt)
            self._last_written_next_run[schedule_id] = nrt
        except Exception as _nr_err:
            logger.debug(f"next_run_time update skipped for {apscheduler_job_id}: {_nr_err}")

    def _forget_job(self, apscheduler_job_id: str, schedule_id: int = None):
        """Evict delta-reload caches when a job leaves the scheduler."""
        self._job_fingerprints.pop(apscheduler_job_id, None)
        self._expired_onetime.pop(apscheduler_job_id, None)
        if schedule_id is not None:
            self._last_written_next_run.pop(schedule_id, None)

    def _get_job_parameters(self, job_id: int) -> Dict[str, Any]:
        """
        Get parameters for a scheduled job.
        
        Args:
            job_id: ID of the scheduled job
            
        Returns:
            Dictionary of parameter name-value pairs
        """
        params = {}
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Get parameters for this job
            query = """
            SELECT ParameterName, ParameterValue, ParameterType
            FROM ScheduledJobParameters
            WHERE ScheduledJobId = ?
            """
            
            cursor.execute(query, job_id)
            
            for row in cursor.fetchall():
                param_name = row[0]
                param_value = row[1]
                param_type = row[2]
                
                # Convert parameter value based on type
                if param_type == 'int':
                    param_value = int(param_value) if param_value else None
                elif param_type == 'float':
                    param_value = float(param_value) if param_value else None
                elif param_type == 'bool':
                    param_value = param_value.lower() in ('true', '1', 'yes') if param_value else False
                elif param_type == 'json':
                    param_value = json.loads(param_value) if param_value else None
                
                params[param_name] = param_value
            
            cursor.close()

        except Exception as e:
            logger.error(f"Error getting job parameters: {str(e)}")
        finally:
            if conn:
                conn.close()

        return params
    
    def _update_schedule_status(self, schedule_id: int, is_active: bool = True):
        """
        Update the status of a schedule in the database.
        
        Args:
            schedule_id: ID of the schedule
            is_active: Whether the schedule is active
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Update schedule status
            query = """
            UPDATE ScheduleDefinitions
            SET IsActive = ?
            WHERE ScheduleId = ?
            """

            cursor.execute(query, is_active, schedule_id)
            conn.commit()

            cursor.close()

        except Exception as e:
            logger.error(f"Error updating schedule status: {str(e)}")
        finally:
            if conn:
                conn.close()
    
    def _update_next_run_time(self, schedule_id: int, next_run_time: Optional[datetime] = None):
        """
        Update the next run time of a schedule.
        
        Args:
            schedule_id: ID of the schedule
            next_run_time: Next scheduled run time (None if no future runs)
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # APScheduler returns next_run_time as a TIMEZONE-AWARE datetime in the trigger's zone
            # (e.g. 09:00-04:00 for an America/New_York cron). The NextRunTime column is naive and
            # the panel formats it as UTC, so normalize to naive-UTC here. This keeps the displayed
            # "next run" correct for ANY trigger zone (UTC schedules are unchanged: 09:00+00:00 ->
            # 09:00). Without this, a zoned schedule would store local wall-clock and display wrong.
            if next_run_time is not None and getattr(next_run_time, "tzinfo", None) is not None:
                next_run_time = next_run_time.astimezone(timezone.utc).replace(tzinfo=None)

            # Update next run time
            query = """
            UPDATE ScheduleDefinitions
            SET NextRunTime = ?
            WHERE ScheduleId = ?
            """

            cursor.execute(query, next_run_time, schedule_id)
            conn.commit()

            cursor.close()

        except Exception as e:
            logger.error(f"Error updating next run time: {str(e)}")
        finally:
            if conn:
                conn.close()
    
    def _increment_run_count(self, schedule_id: int):
        """
        Increment the run count for a schedule.
        
        Args:
            schedule_id: ID of the schedule
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Increment run count
            query = """
            UPDATE ScheduleDefinitions
            SET CurrentRuns = CurrentRuns + 1
            WHERE ScheduleId = ?
            """

            cursor.execute(query, schedule_id)
            conn.commit()

            cursor.close()

        except Exception as e:
            logger.error(f"Error incrementing run count: {str(e)}")
        finally:
            if conn:
                conn.close()
    
    def _update_last_run_time(self, schedule_id: int, last_run_time: datetime):
        """
        Update the last run time of a schedule. Callers pass datetime.utcnow():
        every other stamp in ScheduleDefinitions (StartDate/EndDate/NextRunTime)
        is UTC and the panels render LastRunTime as UTC too (2026-08-22: the
        old datetime.now() showed "Last run" 4 h early on this box).
        
        Args:
            schedule_id: ID of the schedule
            last_run_time: Last run time
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Update last run time
            query = """
            UPDATE ScheduleDefinitions
            SET LastRunTime = ?
            WHERE ScheduleId = ?
            """

            cursor.execute(query, last_run_time, schedule_id)
            conn.commit()

            cursor.close()

        except Exception as e:
            logger.error(f"Error updating last run time: {str(e)}")
        finally:
            if conn:
                conn.close()
    
    def _create_execution_record(self, scheduled_job_id: int, schedule_id: int) -> int:
        """
        Create a record in the execution history table.
        
        Args:
            scheduled_job_id: ID of the scheduled job
            schedule_id: ID of the schedule
            
        Returns:
            ID of the created execution record
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Create execution record
            query = """
            INSERT INTO ScheduleExecutionHistory (
                ScheduleId, ScheduledJobId, StartTime, Status
            )
            VALUES (?, ?, getutcdate(), 'pending')
            """

            cursor.execute(query, schedule_id, scheduled_job_id)
            conn.commit()

            # Get the ID of the created record
            cursor.execute("SELECT @@IDENTITY")
            execution_id = cursor.fetchone()[0]

            cursor.close()

            return execution_id

        except Exception as e:
            logger.error(f"Error creating execution record: {str(e)}")
            return None
        finally:
            if conn:
                conn.close()
    
    def _update_execution_record(
        self, 
        execution_id: int, 
        status: str,
        result_message: Optional[str] = None,
        error_details: Optional[str] = None
    ):
        """
        Update an execution record with results.
        
        Args:
            execution_id: ID of the execution record
            status: Status of the execution ('completed', 'failed', 'skipped')
            result_message: Message with execution results
            error_details: Details of any error that occurred
        """
        if execution_id is None:
            return

        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Update execution record
            query = """
            UPDATE ScheduleExecutionHistory
            SET Status = ?, EndTime = getutcdate(), ResultMessage = ?, ErrorDetails = ?
            WHERE ExecutionId = ?
            """

            cursor.execute(query, status, result_message, error_details, execution_id)
            conn.commit()

            cursor.close()

        except Exception as e:
            logger.error(f"Error updating execution record: {str(e)}")
        finally:
            if conn:
                conn.close()
    
    def _convert_decimal_to_float(self, obj):
        """
        Recursively convert Decimal objects to float in a dictionary or list.
        
        Args:
            obj: Object to convert (dict, list, or other)
            
        Returns:
            Object with Decimal values converted to float
        """
        if isinstance(obj, dict):
            return {k: self._convert_decimal_to_float(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._convert_decimal_to_float(v) for v in obj]
        elif isinstance(obj, decimal.Decimal):
            return float(obj)
        return obj

    def _execute_document_job(self, job_data: Dict[str, Any]):
        """
        Execute a document processor job.
        
        Args:
            job_data: Dictionary with job details
        """
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        target_id = job_data['target_id']
        parameters = job_data.get('parameters', {})
        
        logger.info(f"Executing document job: {job_name} (ID: {scheduled_job_id}, Target: {target_id})")
        
        # Create execution record (None if the insert failed — still run the job)
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        if execution_id is None:
            logger.warning(f"No execution record for document job {job_name}; running without one")

        try:
            # Update execution status
            self._update_execution_record(execution_id, 'running')

            # First, we need to get an authenticated session
            # Let's create a special API endpoint that doesn't require authentication
            print(f"=====>>>>> Calling execute_document_job: {job_name} (ID: {scheduled_job_id}, Target: {target_id})")
            api_url = f"{self.api_base_url}/api/scheduler/execute_document_job/{target_id}"

            # Make API call to run the job. Without an execution_id the endpoint
            # creates its own record (same as a manual run).
            payload = {
                'api_key': os.getenv('API_KEY', ''),  # Pass API key for authentication
                'scheduled_by': 'scheduler',
            }
            if execution_id is not None:
                payload['execution_id'] = int(execution_id)  # Pass the execution ID to prevent duplicate creation
            response = requests.post(api_url, json=payload)

            # Check if the request was successful
            if response.status_code == 200:
                result_message = f"Document job execution triggered successfully."
                status = 'completed'
            else:
                result_message = f"Failed to trigger document job. Status code: {response.status_code}"
                status = 'failed'

            # Update execution record
            self._update_execution_record(
                execution_id,
                status,
                result_message=result_message
            )

            logger.info(f"Document job execution completed: {job_name} with status {status}")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing document job {job_name}: {str(e)}")
            logger.error(error_details)

            # Update execution record
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing document job: {str(e)}",
                error_details=error_details
            )
        finally:
            # The fire consumed this slot whether or not the trigger call
            # succeeded — count it so one-time/max-runs schedules can't be
            # re-added and re-fired forever after a failed attempt.
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())

    def _get_quickjob_data(self, target_id: int):
        """
        Get QuickJob data from the database.
        """
        conn = None
        try:
            conn, cursor = self._db_cursor()

            # Get quick job details
            cursor.execute("""
                SELECT agent_id, ai_system, description
                FROM QuickJob
                WHERE id = ?
            """, target_id)

            row = cursor.fetchone()
            if not row:
                raise Exception(f"Quick job {target_id} not found")

            agent_id = row[0]
            ai_system = row[1]
            description = row[2]

            cursor.close()

            return agent_id, ai_system, description
        except Exception as e:
            logger.error(f"Error getting quick job data: {str(e)}")
            return None, None, None
        finally:
            if conn:
                conn.close()

    def _format_string_for_insert(self, input_string):
        output_string = "'" + str(input_string).replace("'", "''") + "'"
        return output_string
        
    def _execute_sql_no_results(self, sql_query):
        try:
            #logging.debug('Function: _execute_sql_no_results')
            #logging.debug('SQL Statement: ' + str(sql_query))
            # Establish a connection to SQL Server
            conn = pyodbc.connect(get_db_connection_string())

            # Create a cursor object to interact with the database
            cursor = conn.cursor()

            cursor.execute("EXEC tenant.sp_setTenantContext ?", os.getenv('API_KEY'))
            
            # Execute the SQL query
            cursor.execute(sql_query)

            conn.commit()

            cursor.close()
            
            return True
        except Exception as e:
            print(f"Error: {str(e)}")
            return False

    def _log_agent_job(self, job_id, message):
        try:
            import data_config as dcfg

            # Clean string to remove special characters and emojis
            message = safe_log_string(message, 'replace')

            insert_sql = dcfg.SQL_INSERT_QUICK_JOB_LOG.replace('{job_id}', str(job_id)).replace('{message}', self._format_string_for_insert(message))
            
            logger.debug(86 * '-')
            logger.debug(insert_sql)
            logger.debug(86 * '-')

            return self._execute_sql_no_results(insert_sql)
        except Exception as e:
            logger.error(f"Error logging agent job: {str(e)}")
            return False
    
    def _execute_agent_job(self, job_data: Dict[str, Any]):
        """
        Execute an agent job.
        
        Args:
            job_data: Dictionary with job details
        """
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        target_id = job_data['target_id']
        parameters = job_data.get('parameters', {})
        
        logger.info(f"Executing agent job: {job_name} (ID: {scheduled_job_id}, Target: {target_id})")
        
        # Create execution record
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        
        try:
            # Update execution status
            self._update_execution_record(execution_id, 'running')

            _ = self._log_agent_job(target_id, f'Executing agent job {job_name} (ID: {scheduled_job_id}, Target: {target_id})')

            # Get QuickJob data
            agent_id, ai_system, description = self._get_quickjob_data(target_id)

            _ = self._log_agent_job(target_id, f'Calling agent {description} (ID: {agent_id})')
            _ = self._log_agent_job(target_id, f'Prompt: {ai_system}')
            
            # Call the API to run the agent job
            api_url = f"{self.api_base_url}/chat/general_system"
            
            # Get prompt from parameters
            prompt = ai_system
            
            # Prepare payload for the API call
            payload = {
                'agent_id': agent_id,
                'prompt': prompt,
                'hist': '[]'  # Empty history for scheduled runs
            }
            
            # Make API call to run the agent job
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers)
            response.raise_for_status()
            response_data = response.json()

            # Update execution record
            self._update_execution_record(
                execution_id,
                'completed', 
                result_message=f"Agent job completed successfully. Response: {response_data.get('response', '')[:500]}..."
            )
            
            # Update schedule metadata
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())

            _ = self._log_agent_job(target_id, f"Agent job completed successfully. Response: {response_data.get('response', '')[:3000]}...")
            
            logger.info(f"Agent job execution completed: {job_name}")
            
        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing agent job {job_name}: {str(e)}")
            logger.error(error_details)
            
            # Update execution record
            self._update_execution_record(
                execution_id, 
                'failed', 
                result_message=f"Error executing agent job: {str(e)}",
                error_details=error_details
            )

            _ = self._log_agent_job(target_id, f'Error executing agent job: {str(e)}')

    def _execute_command_center_job(self, job_data: Dict[str, Any]):
        """Execute a Command Center scheduled task: re-run the CC graph as the stored user via
        the CC service's internal /api/scheduled/run endpoint (X-API-Key). The prompt, the
        stored identity, and the snapshotted active agent all come from the job parameters.
        Mirrors _execute_agent_job but targets Command Center instead of the General Agent."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        logger.info(f"Executing command_center job: {job_name} (ID: {scheduled_job_id})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')

            user_context = {
                'user_id': _pv('user_id'),
                'tenant_id': _pv('tenant_id'),
                'role': _pv('role'),
                'username': _pv('username'),
                'name': _pv('name'),
                'email': _pv('user_email'),
            }
            payload = {
                'prompt': _pv('prompt'),
                'task_name': _pv('task_name') or job_name,
                'user_context': user_context,
                'agent_id': _pv('agent_id') or None,
                'agent_name': _pv('agent_name') or None,
                'job_id': scheduled_job_id,
            }

            from CommonUtils import get_command_center_api_base_url
            api_url = f"{get_command_center_api_base_url()}/api/scheduled/run"
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers, timeout=600)
            response.raise_for_status()
            response_data = response.json()

            status = response_data.get('status', 'completed')
            summary = (response_data.get('summary') or '')[:500]
            self._update_execution_record(
                execution_id,
                'completed' if status == 'completed' else 'failed',
                result_message=f"CC task {status}. {summary}"
            )
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"command_center job execution completed: {job_name}")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing command_center job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing command_center job: {str(e)}",
                error_details=error_details
            )

    def _execute_portal_workflow_job(self, job_data: Dict[str, Any]):
        """Execute a scheduled PORTAL workflow: deterministically replay the saved login-and-
        download/upload sequence headlessly via the main app's internal portal-workflows runner.
        Mirrors the "Run now" dispatch in scheduler_routes.run_job_now (portal_workflow branch) so
        manual and scheduled runs hit the same endpoint. The browser run can take minutes, so the
        HTTP timeout is generous. Without this executor the engine would skip portal_workflow jobs
        as an unsupported type and they would never fire."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        target_id = job_data.get('target_id')
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        slug = _pv('workflow_slug') or target_id
        owner = _pv('user_id') or _pv('owner_id')
        email_after = str(_pv('email_after') or '0')

        logger.info(f"Executing portal_workflow job: {job_name} (ID: {scheduled_job_id}, slug={slug})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')

            api_url = f"{self.api_base_url}/api/portal-workflows/internal/run"
            payload = {
                'slug': slug,
                'user_id': owner,
                'initiator': 'scheduled',
                'email_after': email_after,
            }
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers, timeout=1500)
            ok = response.status_code == 200

            self._update_execution_record(
                execution_id,
                'completed' if ok else 'failed',
                result_message=f"Portal workflow '{slug}' run {'succeeded' if ok else 'failed'} "
                               f"({response.status_code}). {response.text[:400]}"
            )
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"portal_workflow job execution {'completed' if ok else 'failed'}: {job_name}")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing portal_workflow job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing portal_workflow job: {str(e)}",
                error_details=error_details
            )

    def _execute_automation_job(self, job_data: Dict[str, Any]):
        """Execute a scheduled Automation: run the PINNED version of a persisted
        AI-generated Python solution via the main app's internal automations
        runner (X-API-Key), mirroring the portal_workflow dispatch. The
        automation_id lives in job parameters (TargetId is int-typed; automation
        ids are GUIDs). The runner returns an HONEST tri-state outcome —
        'skipped' (already running) and 'unverified' (ran, but a declared remote
        output could not be checked) are recorded verbatim, never upgraded to a
        bare success. See docs/on-the-fly-automations-plan.md."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        automation_id = _pv('automation_id')
        inputs_raw = _pv('inputs')
        try:
            inputs = json.loads(inputs_raw) if inputs_raw else {}
        except (TypeError, ValueError):
            inputs = {}

        logger.info(f"Executing automation job: {job_name} (ID: {scheduled_job_id}, automation={automation_id})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')
            if not automation_id:
                raise ValueError("job parameter 'automation_id' is missing")

            api_url = f"{self.api_base_url}/automations/api/internal/run"
            payload = {
                'automation_id': automation_id,
                'inputs': inputs,
                'trigger': 'schedule',
                'requested_by': _pv('user_id') or None,
            }
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            # the automation's own manifest timeout governs the subprocess;
            # this HTTP timeout just needs to outlast it (manifest max 86400
            # is not sensible for a scheduled job — 2h covers real use)
            response = requests.post(api_url, json=payload, headers=headers, timeout=7200)
            data = response.json() if response.status_code in (200, 400) else {}
            outcome = data.get('status', 'failed')

            detail = data.get('error') or ''
            if outcome == 'unverified':
                detail = 'ran to completion but a declared remote output was not verified'
            elif outcome == 'skipped':
                detail = data.get('note', 'a run was already in progress')
            message = (f"Automation outcome={outcome} run_id={data.get('run_id', '?')}"
                       + (f". {detail}" if detail else ""))

            # 'completed' only for outcomes that are not failures; the honest
            # outcome string always travels in the message
            record_status = 'completed' if outcome in ('success', 'skipped', 'unverified') else 'failed'
            self._update_execution_record(execution_id, record_status, result_message=message[:500])
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"automation job {record_status}: {job_name} ({message})")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing automation job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing automation job: {str(e)}",
                error_details=error_details
            )

    def _execute_agent_session_job(self, job_data: Dict[str, Any]):
        """Execute a scheduled Agent session: POST the stored prompt to The
        Agent service (agent_service, HOST_PORT+110) which runs a headless
        brain turn AS the user who created the schedule and reports the result
        into that user's My Work queue (and, when the job carries the chat
        session it was scheduled from, into that conversation). Mirrors the
        automation dispatch; the honest subtype string always travels in the
        message."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        prompt = _pv('prompt')
        logger.info(f"Executing agent session job: {job_name} (ID: {scheduled_job_id})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')
            if not prompt:
                raise ValueError("job parameter 'prompt' is missing")

            agent_port = os.getenv('AGENT_SERVICE_PORT') or str(
                int(os.getenv('HOST_PORT', '5001')) + 110)
            api_url = f"http://127.0.0.1:{agent_port}/api/run"
            payload = {
                'prompt': prompt,
                'user_id': _pv('user_id') or 0,
                'role': _pv('role') or 2,
                'username': _pv('username') or 'scheduler',
                'job_name': job_name,
                'scheduled_job_id': scheduled_job_id,
                # Deferred-results-to-chat (2026-08-22): the chat session the task
                # was scheduled from (set by The Agent's schedule_agent_task). The
                # Agent appends each firing's result to that conversation when it
                # can (AGENT_DEFER_TO_CHAT) and falls back to My Work only.
                'session_id': _pv('session_id') or '',
                # the zone the user thinks in (set by schedule_agent_task) — The
                # Agent states times in it and defaults chained schedules to it
                'timezone': _pv('user_timezone') or _pv('timezone') or '',
            }
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers,
                                     timeout=3600)
            data = response.json() if response.status_code in (200, 400) else {}
            ok = bool(data.get('ok'))
            message = (f"Agent session outcome={'success' if ok else data.get('subtype', 'failed')} "
                       f"session={data.get('session_id', '?')} "
                       f"work_item={data.get('work_item_id', '-')}")
            record_status = 'completed' if ok else 'failed'
            self._update_execution_record(execution_id, record_status,
                                          result_message=message[:500])
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"agent session job {record_status}: {job_name} ({message})")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing agent session job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing agent session job: {str(e)}",
                error_details=error_details
            )

    def _execute_view_refresh_job(self, job_data: Dict[str, Any]):
        """Refresh a saved View's tile cache via The Agent service — pinned
        SQL / pinned automations only, zero LLM. Runs as the stored principal
        (the schedule's creator) so plain viewers see current cache without
        needing run rights themselves."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        logger.info(f"Executing view refresh job: {job_name} (ID: {scheduled_job_id})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')
            if not _pv('view_name'):
                raise ValueError("job parameter 'view_name' is missing")

            agent_port = os.getenv('AGENT_SERVICE_PORT') or str(
                int(os.getenv('HOST_PORT', '5001')) + 110)
            api_url = f"http://127.0.0.1:{agent_port}/api/views/refresh-cache"
            payload = {
                'name': _pv('view_name'),
                'scope': _pv('view_scope'),
                'group_id': _pv('view_group_id') or 0,
                'user_id': _pv('user_id') or 0,
                'role': _pv('role') or 2,
                'username': _pv('username') or 'scheduler',
            }
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers,
                                     timeout=600)
            data = response.json() if response.status_code in (200, 404) else {}
            ok = bool(data.get('ok'))
            message = (f"View refresh {'ok' if ok else 'PARTIAL/FAILED'}: "
                       f"{data.get('tiles_ok', 0)}/{data.get('tiles_total', '?')} "
                       f"tiles; errors={data.get('errors') or (response.status_code if response.status_code >= 400 else 'none')}")
            record_status = 'completed' if ok else 'failed'
            self._update_execution_record(execution_id, record_status,
                                          result_message=message[:500])
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"view refresh job {record_status}: {job_name} ({message})")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing view refresh job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing view refresh job: {str(e)}",
                error_details=error_details
            )

    def _execute_view_email_job(self, job_data: Dict[str, Any]):
        """Refresh a saved View and EMAIL it as a rendered dashboard, via The
        Agent service. Runs as the stored principal (the schedule's creator) and
        sends from THEIR agent email address.

        Deliberately not gated by the email approval queue: scheduling the job
        IS the consent (the recipients were named then). The service still
        honors the per-address outbound kill switch.

        The send outcome goes into the execution record — a daily email that
        silently stopped working must be visible in scheduler history, not just
        absent from an inbox."""
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        parameters = job_data.get('parameters', {})

        def _pv(name, default=''):
            v = parameters.get(name, default)
            return v.get('value', default) if isinstance(v, dict) else v

        logger.info(f"Executing view email job: {job_name} (ID: {scheduled_job_id})")
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        try:
            self._update_execution_record(execution_id, 'running')
            if not _pv('view_name'):
                raise ValueError("job parameter 'view_name' is missing")
            recipients = [a for a in str(_pv('to') or '').split(',') if a.strip()]
            if not recipients:
                raise ValueError("job parameter 'to' is missing")

            agent_port = os.getenv('AGENT_SERVICE_PORT') or str(
                int(os.getenv('HOST_PORT', '5001')) + 110)
            api_url = f"http://127.0.0.1:{agent_port}/api/views/email"
            payload = {
                'name': _pv('view_name'),
                'view_scope': _pv('view_scope'),
                'view_group_id': _pv('view_group_id') or 0,
                'user_id': _pv('user_id') or 0,
                'role': _pv('role') or 2,
                'username': _pv('username') or 'scheduler',
                'to': [a.strip() for a in recipients],
                'subject': _pv('subject'),
                'note': _pv('note'),
            }
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers,
                                     timeout=900)
            data = response.json() if response.status_code in (200, 400, 403, 404) else {}
            ok = bool(data.get('ok'))
            if ok:
                message = (f"Dashboard emailed to {len(recipients)} recipient(s): "
                           f"{data.get('refresh', 'refresh state unknown')}")
            else:
                message = (f"NOT sent (HTTP {response.status_code}): "
                           f"{data.get('error') or data.get('detail') or response.text[:200]}")
            self._update_execution_record(execution_id,
                                          'completed' if ok else 'failed',
                                          result_message=message[:500])
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            logger.info(f"view email job {'completed' if ok else 'FAILED'}: "
                        f"{job_name} ({message})")

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing view email job {job_name}: {str(e)}")
            logger.error(error_details)
            self._update_execution_record(
                execution_id,
                'failed',
                result_message=f"Error executing view email job: {str(e)}",
                error_details=error_details
            )

    def _execute_workflow_job(self, job_data: Dict[str, Any]):
        """
        Execute a workflow job.

        Args:
            job_data: Dictionary with job details
        """
        scheduled_job_id = job_data['scheduled_job_id']
        schedule_id = job_data['schedule_id']
        job_name = job_data['job_name']
        target_id = job_data['target_id']
        parameters = job_data.get('parameters', {})
        
        logger.info(f"Executing workflow job: {job_name} (ID: {scheduled_job_id}, Target: {target_id})")
        
        # Create execution record
        execution_id = self._create_execution_record(scheduled_job_id, schedule_id)
        
        try:
            # Update execution status
            self._update_execution_record(execution_id, 'running')
            
            # Call the API to run the workflow
            api_url = f"{self.api_base_url}/api/workflow/run"
            
            # Prepare payload for the API call
            payload = {
                'workflow_id': target_id,
                'initiator': 'scheduler'
            }
            
            # Add any additional parameters (never the scheduler's own per-schedule keys)
            run_variables = workflow_run_variables(parameters)
            if run_variables:
                payload['variables'] = run_variables

            # Not while the previous run of this workflow is still in progress
            # (this schedule's setting, on unless switched off). The engine that
            # runs workflows decides and answers status 'skipped'.
            if schedule_skips_if_running(parameters, schedule_id):
                payload['skip_if_running'] = True

            # Make API call to run the workflow
            headers = {'X-API-Key': os.getenv('API_KEY', '')}
            response = requests.post(api_url, json=payload, headers=headers)
            response.raise_for_status()
            response_data = response.json()

            if isinstance(response_data, dict) and response_data.get('status') == 'skipped':
                # Nothing was started: recorded as 'skipped' with the reason, and
                # neither the run count nor the last run time moves.
                message = str(response_data.get('message')
                              or 'Skipped: the previous run of this workflow is still in progress.')
                self._update_execution_record(execution_id, 'skipped', result_message=message[:1000])
                logger.warning(f"Workflow job skipped: {job_name} (schedule {schedule_id}, "
                               f"workflow {target_id}). {message}")
                return

            # Update execution record
            self._update_execution_record(
                execution_id,
                'completed', 
                result_message=f"Workflow started successfully. Execution ID: {response_data.get('execution_id', 'Unknown')}"
            )
            
            # Update schedule metadata
            self._increment_run_count(schedule_id)
            self._update_last_run_time(schedule_id, datetime.utcnow())
            
            logger.info(f"Workflow job execution completed: {job_name}")
            
        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Error executing workflow job {job_name}: {str(e)}")
            logger.error(error_details)
            
            # Update execution record
            self._update_execution_record(
                execution_id, 
                'failed', 
                result_message=f"Error executing workflow job: {str(e)}",
                error_details=error_details
            )