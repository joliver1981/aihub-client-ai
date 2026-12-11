# scheduler_routes.py
"""
Flask routes for the Job Scheduler API.
This module provides endpoints for managing scheduled jobs.
"""

import os
import logging
from datetime import datetime, timedelta
from flask import Blueprint, request, jsonify, current_app
import pyodbc
from croniter import croniter
import json
import requests
from CommonUtils import get_db_connection
from role_decorators import api_key_or_session_required
import re


# Create blueprint
scheduler_bp = Blueprint('scheduler', __name__, url_prefix='/api/scheduler')

# Configure logging
logger = logging.getLogger(__name__)

# Helper function to get database connection
# def get_db_connection():
#     try:
#         # Get connection string from app config
#         connection_string = current_app.config.get('SQLALCHEMY_DATABASE_URI')
#         if not connection_string:
#             # Fallback to environment variable
#             connection_string = os.getenv('DB_CONNECTION_STRING')
        
#         # Create connection
#         conn = pyodbc.connect(connection_string)
#         return conn
#     except Exception as e:
#         logger.error(f"Error connecting to database: {str(e)}")
#         raise

# Helper function to set tenant context
def set_tenant_context(cursor, tenant_id=None):
    """Set tenant context for multi-tenant environments"""
    try:
        tenant_id = tenant_id or os.getenv('API_KEY')
        if tenant_id:
            cursor.execute("EXEC tenant.sp_setTenantContext ?", tenant_id)
    except Exception as e:
        logger.error(f"Error setting tenant context: {str(e)}")
        raise

# Helper function to validate cron expression
def is_valid_cron(cron_expression):
    """Validate a cron expression"""
    try:
        # Check if croniter can parse it
        croniter(cron_expression)
        return True
    except Exception:
        return False

#######################
# API Routes
#######################

@scheduler_bp.route('/jobs', methods=['GET'])
def get_jobs():
    """Get all scheduled jobs"""
    try:
        print('Getting scheduled jobs...')
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Query jobs
        query = """
        SELECT j.ScheduledJobId, j.JobName, j.JobType, j.TargetId, j.Description,
               j.CreatedBy, j.CreatedAt, j.ModifiedBy, j.ModifiedAt, j.IsActive
        FROM ScheduledJobs j
        ORDER BY j.CreatedAt DESC
        """
        
        cursor.execute(query)
        
        # Process results
        jobs = []
        for row in cursor.fetchall():
            job = {
                'id': row[0],
                'name': row[1],
                'type': row[2],
                'target_id': row[3],
                'description': row[4],
                'created_by': row[5],
                'created_at': row[6].isoformat() if row[6] else None,
                'modified_by': row[7],
                'modified_at': row[8].isoformat() if row[8] else None,
                'is_active': bool(row[9])
            }
            jobs.append(job)
        
        cursor.close()
        conn.close()
        print('Jobs:', jobs)
        
        return jsonify(jobs)
        
    except Exception as e:
        logger.error(f"Error getting jobs: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>', methods=['GET'])
def get_job(job_id):
    """Get details of a specific job"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Query job
        query = """
        SELECT j.ScheduledJobId, j.JobName, j.JobType, j.TargetId, j.Description,
               j.CreatedBy, j.CreatedAt, j.ModifiedBy, j.ModifiedAt, j.IsActive
        FROM ScheduledJobs j
        WHERE j.ScheduledJobId = ?
        """
        
        cursor.execute(query, job_id)
        
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'Job not found'}), 404
        
        job = {
            'id': row[0],
            'name': row[1],
            'type': row[2],
            'target_id': row[3],
            'description': row[4],
            'created_by': row[5],
            'created_at': row[6].isoformat() if row[6] else None,
            'modified_by': row[7],
            'modified_at': row[8].isoformat() if row[8] else None,
            'is_active': bool(row[9])
        }
        
        # Get job schedules
        schedules_query = """
        SELECT s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive
        FROM ScheduleDefinitions s
        WHERE s.ScheduledJobId = ?
        """
        
        cursor.execute(schedules_query, job_id)
        
        schedules = []
        for row in cursor.fetchall():
            schedule = {
                'id': row[0],
                'type': row[1],
                'interval_seconds': row[2],
                'interval_minutes': row[3],
                'interval_hours': row[4],
                'interval_days': row[5],
                'interval_weeks': row[6],
                'cron_expression': row[7],
                'start_date': row[8].isoformat() if row[8] else None,
                'end_date': row[9].isoformat() if row[9] else None,
                'next_run_time': row[10].isoformat() if row[10] else None,
                'last_run_time': row[11].isoformat() if row[11] else None,
                'max_runs': row[12],
                'current_runs': row[13],
                'is_active': bool(row[14])
            }
            schedules.append(schedule)
        
        job['schedules'] = schedules
        
        # Get job parameters
        params_query = """
        SELECT ParameterName, ParameterValue, ParameterType
        FROM ScheduledJobParameters
        WHERE ScheduledJobId = ?
        """
        
        cursor.execute(params_query, job_id)
        
        parameters = {}
        for row in cursor.fetchall():
            param_name = row[0]
            param_value = row[1]
            param_type = row[2]
            
            parameters[param_name] = {
                'value': param_value,
                'type': param_type
            }
        
        job['parameters'] = parameters
        
        cursor.close()
        conn.close()
        
        return jsonify(job)
        
    except Exception as e:
        logger.error(f"Error getting job: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs', methods=['POST'])
def create_job():
    """Create a new scheduled job"""
    try:
        # Get request data
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        # Required fields
        job_name = data.get('name')
        job_type = data.get('type')
        target_id = data.get('target_id')
        
        if not job_name or not job_type or not target_id:
            return jsonify({'error': 'Missing required fields (name, type, target_id)'}), 400

        # ScheduledJobs.TargetId is an INT column. Job types that carry their real target (a slug or
        # GUID) in `parameters` — portal_workflow, automation — only need a numeric placeholder here;
        # coerce so a non-numeric target can never reach the INT column as a raw string (that surfaced
        # to the user as a raw SQL "Conversion failed … to data type int" 500 — see AIHUB-0065). For
        # other job types a non-integer target is a client error, answered cleanly, not as a DB crash.
        try:
            target_id = int(target_id)
        except (TypeError, ValueError):
            if job_type in ("portal_workflow", "automation"):
                target_id = 0
            else:
                return jsonify({'error': f"target_id must be an integer for job type '{job_type}'"}), 400

        # Optional fields
        description = data.get('description', '')
        created_by = data.get('created_by', 'system')
        is_active = data.get('is_active', True)
        
        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Create job
        job_query = """
        INSERT INTO ScheduledJobs (
            JobName, JobType, TargetId, Description, CreatedBy, CreatedAt, IsActive
        )
        VALUES (?, ?, ?, ?, ?, getutcdate(), ?)
        """
        
        cursor.execute(job_query, job_name, job_type, target_id, description, created_by, is_active)
        conn.commit()
        
        # Get the ID of the created job
        cursor.execute("SELECT @@IDENTITY")
        job_id = cursor.fetchone()[0]
        
        # Create parameters if provided
        parameters = data.get('parameters', {})
        if parameters:
            params_query = """
            INSERT INTO ScheduledJobParameters (
                ScheduledJobId, ParameterName, ParameterValue, ParameterType
            )
            VALUES (?, ?, ?, ?)
            """
            
            for param_name, param_data in parameters.items():
                param_value = param_data.get('value', '')
                param_type = param_data.get('type', 'string')
                
                cursor.execute(params_query, job_id, param_name, param_value, param_type)
            
            conn.commit()
        
        # Create schedule if provided
        schedule = data.get('schedule')
        if schedule:
            schedule_id = _create_schedule(cursor, job_id, schedule)

            if not schedule_id:
                return jsonify({'error': 'Failed to create schedule'}), 500

            # Persist the schedule. _create_schedule INSERTs but does not commit, and the
            # job/params commits above don't cover it — so without this the ScheduleDefinitions
            # row is rolled back on conn.close() and the job never fires. Latent bug, surfaced
            # by the inline job+schedule create path (only reached when 'schedule' is supplied).
            conn.commit()

        # Return the created job
        cursor.close()
        conn.close()
        
        return jsonify({
            'id': job_id,
            'name': job_name,
            'type': job_type,
            'target_id': target_id,
            'description': description,
            'created_by': created_by,
            'is_active': is_active
        }), 201
        
    except Exception as e:
        # Log the full detail (incl. any DB driver text) but never leak a raw SQL/ODBC exception to
        # the caller — return a clean message (see AIHUB-0065).
        logger.error(f"Error creating job: {str(e)}", exc_info=True)
        return jsonify({'error': 'Could not create the scheduled job — please check the configuration and try again.'}), 500

@scheduler_bp.route('/jobs/<int:job_id>', methods=['PUT'])
def update_job(job_id):
    """Update a scheduled job"""
    try:
        # Get request data
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Check if job exists
        cursor.execute("SELECT 1 FROM ScheduledJobs WHERE ScheduledJobId = ?", job_id)
        if not cursor.fetchone():
            return jsonify({'error': 'Job not found'}), 404
        
        # Fields to update
        job_name = data.get('name')
        description = data.get('description')
        is_active = data.get('is_active')
        
        # Build update query
        update_fields = []
        params = []
        
        if job_name is not None:
            update_fields.append("JobName = ?")
            params.append(job_name)
        
        if description is not None:
            update_fields.append("Description = ?")
            params.append(description)
        
        if is_active is not None:
            update_fields.append("IsActive = ?")
            params.append(is_active)
        
        # Add modified fields
        update_fields.append("ModifiedBy = ?")
        params.append(data.get('modified_by', 'system'))
        
        update_fields.append("ModifiedAt = getutcdate()")
        
        # Add job_id to params
        params.append(job_id)
        
        # Update job if fields provided
        if update_fields:
            query = f"""
            UPDATE ScheduledJobs
            SET {', '.join(update_fields)}
            WHERE ScheduledJobId = ?
            """
            
            cursor.execute(query, *params)
            conn.commit()
        
        # Update parameters if provided
        parameters = data.get('parameters')
        if parameters is not None:
            # First delete existing parameters
            cursor.execute("DELETE FROM ScheduledJobParameters WHERE ScheduledJobId = ?", job_id)
            
            # Then insert new parameters
            params_query = """
            INSERT INTO ScheduledJobParameters (
                ScheduledJobId, ParameterName, ParameterValue, ParameterType
            )
            VALUES (?, ?, ?, ?)
            """
            
            for param_name, param_data in parameters.items():
                param_value = param_data.get('value', '')
                param_type = param_data.get('type', 'string')
                
                cursor.execute(params_query, job_id, param_name, param_value, param_type)
            
            conn.commit()
        
        # Return success
        cursor.close()
        conn.close()
        
        return jsonify({'message': f'Job {job_id} updated successfully'})
        
    except Exception as e:
        logger.error(f"Error updating job: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>', methods=['DELETE'])
def delete_job(job_id):
    """Delete a scheduled job"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Check if job exists
        cursor.execute("SELECT 1 FROM ScheduledJobs WHERE ScheduledJobId = ?", job_id)
        if not cursor.fetchone():
            return jsonify({'error': 'Job not found'}), 404
        
        # Delete the job (will cascade to schedules and parameters due to foreign key constraints)
        cursor.execute("DELETE FROM ScheduledJobs WHERE ScheduledJobId = ?", job_id)
        conn.commit()
        
        cursor.close()
        conn.close()
        
        return jsonify({'message': f'Job {job_id} deleted successfully'})
        
    except Exception as e:
        logger.error(f"Error deleting job: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>/schedules', methods=['GET'])
def get_job_schedules(job_id):
    """Get schedules for a specific job"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Check if a scheduler job exists for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = 'document' AND TargetId = ?", job_id)
        row = cursor.fetchone()
        
        # If no scheduler job exists, create one
        if not row:
            print(f'Creating scheduler job for document job {job_id}')
            
            # Get document job info to use for scheduler job name
            document_job_name = f"Document Job {job_id}"
            try:
                cursor.execute("SELECT JobName FROM DocumentJobs WHERE JobID = ?", job_id)
                doc_job_row = cursor.fetchone()
                if doc_job_row and doc_job_row[0]:
                    document_job_name = doc_job_row[0]
            except:
                # If we can't get the name, just use the default
                pass
                
            # Create a scheduler job for this document job
            cursor.execute("""
                INSERT INTO ScheduledJobs (
                    JobName, JobType, TargetId, Description, CreatedBy, CreatedAt, IsActive
                )
                VALUES (?, 'document', ?, 'Auto-created scheduler job for document processing', 'system', getutcdate(), 1)
            """, document_job_name, job_id)
            conn.commit()
            
            # Get the ID of the newly created scheduler job
            cursor.execute("SELECT @@IDENTITY")
            scheduled_job_id = cursor.fetchone()[0]
        else:
            scheduled_job_id = row[0]
        
        # Query schedules for this scheduler job
        query = """
        SELECT s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive
        FROM ScheduleDefinitions s
        WHERE s.ScheduledJobId = ?
        """
        
        cursor.execute(query, scheduled_job_id)
        
        schedules = []
        for row in cursor.fetchall():
            schedule = {
                'id': row[0],
                'type': row[1],
                'interval_seconds': row[2],
                'interval_minutes': row[3],
                'interval_hours': row[4],
                'interval_days': row[5],
                'interval_weeks': row[6],
                'cron_expression': row[7],
                'start_date': row[8].isoformat() if row[8] else None,
                'end_date': row[9].isoformat() if row[9] else None,
                'next_run_time': row[10].isoformat() if row[10] else None,
                'last_run_time': row[11].isoformat() if row[11] else None,
                'max_runs': row[12],
                'current_runs': row[13],
                'is_active': bool(row[14])
            }
            schedules.append(schedule)
        
        cursor.close()
        conn.close()
        
        return jsonify(schedules)  # Return empty list if no schedules
        
    except Exception as e:
        logger.error(f"Error getting job schedules: {str(e)}")
        return jsonify({'error': str(e)}), 500
    

# TODO: Eventually migrate document scheduler code to these generic routes
@scheduler_bp.route('/types/<string:job_type>/schedules', methods=['GET'])
@api_key_or_session_required(min_role=2)
def get_all_schedules_by_type(job_type):
    """Get all workflow schedules"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Query for all workflow jobs and their schedules
        query = """
        SELECT j.ScheduledJobId, j.JobName, j.JobType, j.TargetId, 
               s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive,
               w.workflow_name,
               JSON_VALUE(w.workflow_data, '$.kind') AS workflow_kind
        FROM ScheduledJobs j
        JOIN ScheduleDefinitions s ON j.ScheduledJobId = s.ScheduledJobId
        LEFT JOIN Workflows w ON j.TargetId = w.id
        WHERE j.JobType = ?
        ORDER BY w.workflow_name, s.StartDate DESC
        """
        
        cursor.execute(query, job_type)
        
        schedules = []
        for row in cursor.fetchall():
            schedule = {
                'id': row[4],                     # ScheduleId
                'workflow_id': row[3],            # TargetId
                'scheduled_job_id': row[0],       # ScheduledJobId
                'workflow_name': row[19] or f"Workflow {row[3]}",  # workflow_name or fallback
                'type': row[5],                   # ScheduleType
                'interval_seconds': row[6],
                'interval_minutes': row[7],
                'interval_hours': row[8],
                'interval_days': row[9],
                'interval_weeks': row[10],
                'cron_expression': row[11],
                'start_date': row[12].isoformat() if row[12] else None,
                'end_date': row[13].isoformat() if row[13] else None,
                'next_run_time': row[14].isoformat() if row[14] else None,
                'last_run_time': row[15].isoformat() if row[15] else None,
                'max_runs': row[16],
                'current_runs': row[17],
                'is_active': bool(row[18]),
                # 'code_flow' for a Code Flow (same table, same job type); None for a visual workflow
                'workflow_kind': row[20],
            }
            schedules.append(schedule)
        
        # each schedule's cron zone (its own, else the job's; None = UTC)
        zones = _schedule_zones(cursor, [sc['scheduled_job_id'] for sc in schedules])
        for sc in schedules:
            sc['timezone'] = _zone_for(zones, sc['scheduled_job_id'], sc['id'])

        # each schedule's overlap rule (on unless switched off) and, when its
        # most recent run was skipped by that rule, when and why
        overlap_off = _schedules_allowing_overlap(cursor, [sc['scheduled_job_id'] for sc in schedules])
        try:
            last_skips = _last_skips(cursor, [sc['id'] for sc in schedules])
        except Exception as skip_err:
            logger.warning(f"Could not read the last skipped runs: {skip_err}")
            last_skips = {}
        for sc in schedules:
            sc['skip_if_running'] = (int(sc['scheduled_job_id']), int(sc['id'])) not in overlap_off
            sc['last_skip'] = last_skips.get(int(sc['id']))

        cursor.close()
        conn.close()

        return jsonify(schedules)

    except Exception as e:
        logger.error(f"Error getting workflow schedules: {str(e)}")
        return jsonify({'error': str(e)}), 500

    

# TODO: Eventually migrate document scheduler code to these generic routes
@scheduler_bp.route('/jobs/<int:job_id>/types/<string:job_type>/schedules', methods=['GET'])
@api_key_or_session_required(min_role=2)
def get_job_schedules_by_type_and_target_id(job_id, job_type):
    """Get schedules for a specific job"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Check if a scheduler job exists for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = ? AND TargetId = ?", job_type, job_id)
        row = cursor.fetchone()
        
        # If no scheduler job exists, create one
        if not row:
            print(f'Creating scheduler job for type {job_type} job {job_id}')
            
            # Get document job info to use for scheduler job name
            document_job_name = f"{job_type} Job {job_id}"
            try:
                if str(job_type).lower() == 'document':
                    cursor.execute("SELECT JobName FROM DocumentJobs WHERE JobID = ?", job_id)
                elif str(job_type).lower() == 'workflow':
                    cursor.execute("SELECT workflow_name FROM Workflows WHERE id = ?", job_id)
                else:
                    cursor.execute("SELECT ?", document_job_name)
                doc_job_row = cursor.fetchone()
                if doc_job_row and doc_job_row[0]:
                    document_job_name = doc_job_row[0]
            except:
                # If we can't get the name, just use the default
                pass
                
            # Create a scheduler job for this document job
            cursor.execute("""
                INSERT INTO ScheduledJobs (
                    JobName, JobType, TargetId, Description, CreatedBy, CreatedAt, IsActive
                )
                VALUES (?, ?, ?, 'Auto-created scheduler job', 'system', getutcdate(), 1)
            """, document_job_name, job_type, job_id)
            conn.commit()
            
            # Get the ID of the newly created scheduler job
            cursor.execute("SELECT @@IDENTITY")
            scheduled_job_id = cursor.fetchone()[0]
        else:
            scheduled_job_id = row[0]
        
        # Query schedules for this scheduler job
        query = """
        SELECT s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive
        FROM ScheduleDefinitions s
        WHERE s.ScheduledJobId = ?
        """
        
        cursor.execute(query, scheduled_job_id)
        
        schedules = []
        for row in cursor.fetchall():
            schedule = {
                'id': row[0],
                'type': row[1],
                'interval_seconds': row[2],
                'interval_minutes': row[3],
                'interval_hours': row[4],
                'interval_days': row[5],
                'interval_weeks': row[6],
                'cron_expression': row[7],
                'start_date': row[8].isoformat() if row[8] else None,
                'end_date': row[9].isoformat() if row[9] else None,
                'next_run_time': row[10].isoformat() if row[10] else None,
                'last_run_time': row[11].isoformat() if row[11] else None,
                'max_runs': row[12],
                'current_runs': row[13],
                'is_active': bool(row[14])
            }
            schedules.append(schedule)
        
        zones = _schedule_zones(cursor, [scheduled_job_id])
        overlap_off = _schedules_allowing_overlap(cursor, [scheduled_job_id])
        for sc in schedules:
            sc['timezone'] = _zone_for(zones, scheduled_job_id, sc['id'])
            sc['skip_if_running'] = (int(scheduled_job_id), int(sc['id'])) not in overlap_off

        cursor.close()
        conn.close()

        return jsonify(schedules)  # Return empty list if no schedules
        
    except Exception as e:
        logger.error(f"Error getting job schedules: {str(e)}")
        return jsonify({'error': str(e)}), 500

    
@scheduler_bp.route('/jobs/<int:job_id>/schedules/<int:schedule_id>', methods=['GET'])
def get_job_schedule(job_id, schedule_id):
    """Get details of a specific schedule"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = 'document' AND TargetId = ?", job_id)
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'No scheduler job found for this document job'}), 404
        
        scheduled_job_id = row[0]
        
        # Query for the specific schedule
        query = """
        SELECT s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive
        FROM ScheduleDefinitions s
        WHERE s.ScheduleId = ? AND s.ScheduledJobId = ?
        """
        
        cursor.execute(query, schedule_id, scheduled_job_id)
        
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'Schedule not found'}), 404
        
        schedule = {
            'id': row[0],
            'type': row[1],
            'interval_seconds': row[2],
            'interval_minutes': row[3],
            'interval_hours': row[4],
            'interval_days': row[5],
            'interval_weeks': row[6],
            'cron_expression': row[7],
            'start_date': row[8].isoformat() if row[8] else None,
            'end_date': row[9].isoformat() if row[9] else None,
            'next_run_time': row[10].isoformat() if row[10] else None,
            'last_run_time': row[11].isoformat() if row[11] else None,
            'max_runs': row[12],
            'current_runs': row[13],
            'is_active': bool(row[14])
        }
        
        cursor.close()
        conn.close()
        
        return jsonify(schedule)
        
    except Exception as e:
        logger.error(f"Error getting schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500
    

@scheduler_bp.route('/jobs/<int:job_id>/types/<string:job_type>/schedules/<int:schedule_id>', methods=['GET'])
@api_key_or_session_required(min_role=2)
def get_job_schedule_by_type(job_id, job_type, schedule_id):
    """Get details of a specific schedule"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = ? AND TargetId = ?", job_type, job_id)
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'No scheduler job found for this job'}), 404
        
        scheduled_job_id = row[0]
        
        # Query for the specific schedule
        query = """
        SELECT s.ScheduleId, s.ScheduleType, 
               s.IntervalSeconds, s.IntervalMinutes, s.IntervalHours, s.IntervalDays, s.IntervalWeeks,
               s.CronExpression, s.StartDate, s.EndDate, s.NextRunTime, s.LastRunTime, s.MaxRuns, s.CurrentRuns,
               s.IsActive
        FROM ScheduleDefinitions s
        WHERE s.ScheduleId = ? AND s.ScheduledJobId = ?
        """
        
        cursor.execute(query, schedule_id, scheduled_job_id)
        
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'Schedule not found'}), 404
        
        schedule = {
            'id': row[0],
            'type': row[1],
            'interval_seconds': row[2],
            'interval_minutes': row[3],
            'interval_hours': row[4],
            'interval_days': row[5],
            'interval_weeks': row[6],
            'cron_expression': row[7],
            'start_date': row[8].isoformat() if row[8] else None,
            'end_date': row[9].isoformat() if row[9] else None,
            'next_run_time': row[10].isoformat() if row[10] else None,
            'last_run_time': row[11].isoformat() if row[11] else None,
            'max_runs': row[12],
            'current_runs': row[13],
            'is_active': bool(row[14])
        }
        schedule['timezone'] = _zone_for(_schedule_zones(cursor, [scheduled_job_id]),
                                         scheduled_job_id, schedule_id)
        # the overlap rule: on unless this schedule switched it off
        schedule['skip_if_running'] = (
            (int(scheduled_job_id), int(schedule_id))
            not in _schedules_allowing_overlap(cursor, [scheduled_job_id]))

        cursor.close()
        conn.close()

        return jsonify(schedule)
        
    except Exception as e:
        logger.error(f"Error getting schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>/schedules', methods=['POST'])
def create_job_schedule(job_id):
    """Create a new schedule for a job"""
    try:
        # Get request data
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        print('Create job schedule data:', data)
        
        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Check if a scheduler job exists for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = 'document' AND TargetId = ?", job_id)
        row = cursor.fetchone()
        
        # If no scheduler job exists, create one
        if not row:
            print(f'Creating scheduler job for document job {job_id}')
            
            # Get document job info to use for scheduler job name
            document_job_name = f"Document Job {job_id}"
            try:
                cursor.execute("SELECT JobName FROM DocumentJobs WHERE JobID = ?", job_id)
                doc_job_row = cursor.fetchone()
                if doc_job_row and doc_job_row[0]:
                    document_job_name = doc_job_row[0]
            except:
                # If we can't get the name, just use the default
                pass
                
            # Create a scheduler job for this document job
            cursor.execute("""
                INSERT INTO ScheduledJobs (
                    JobName, JobType, TargetId, Description, CreatedBy, CreatedAt, IsActive
                )
                VALUES (?, 'document', ?, 'Auto-created scheduler job for document processing', 'system', getutcdate(), 1)
            """, document_job_name, job_id)
            conn.commit()
            
            # Get the ID of the newly created scheduler job
            cursor.execute("SELECT @@IDENTITY")
            scheduled_job_id = cursor.fetchone()[0]
        else:
            scheduled_job_id = row[0]
        
        # Create schedule for the scheduled_job_id (not the document job_id)
        schedule_id = _create_schedule(cursor, scheduled_job_id, data)
        
        if not schedule_id:
            return jsonify({'error': 'Failed to create schedule'}), 500
        
        # Commit changes
        conn.commit()
        
        # Return the created schedule
        cursor.close()
        conn.close()
        
        return jsonify({
            'id': schedule_id,
            'job_id': job_id,  # Return the document job ID for consistency in the API
            'scheduled_job_id': scheduled_job_id,  # Also return the scheduled job ID for reference
            'type': data.get('type'),
            'is_active': data.get('is_active', True)
        }), 201
        
    except Exception as e:
        logger.error(f"Error creating job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500
    

@scheduler_bp.route('/jobs/<int:job_id>/types/<string:job_type>/schedules', methods=['POST'])
@api_key_or_session_required(min_role=2)
def create_job_schedule_by_type(job_id, job_type):
    """Create a new schedule for a job"""
    try:
        # Get request data
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400

        # Optional zone a CRON schedule fires in (validated before anything is written)
        zone, zone_error = _canonical_zone(data.get('timezone'))
        if zone_error:
            return jsonify({'error': zone_error}), 400
        if data.get('type') != 'cron':
            zone = ''      # interval / one-time schedules are absolute instants

        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()

        # Set tenant context
        set_tenant_context(cursor)

        # Check if a scheduler job exists for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = ? AND TargetId = ?", job_type, job_id)
        row = cursor.fetchone()

        # If no scheduler job exists, create one
        if not row:
            print(f'Creating scheduler job for {job_type} job {job_id}')
            
            # Get document job info to use for scheduler job name
            document_job_name = f"Document Job {job_id}"
            try:
                if str(job_type).lower() == 'document':
                    cursor.execute("SELECT JobName FROM DocumentJobs WHERE JobID = ?", job_id)
                elif str(job_type).lower() == 'workflow':
                    cursor.execute("SELECT workflow_name FROM Workflows WHERE id = ?", job_id)
                else:
                    cursor.execute("SELECT ?", document_job_name)
                doc_job_row = cursor.fetchone()
                if doc_job_row and doc_job_row[0]:
                    document_job_name = doc_job_row[0]
            except:
                # If we can't get the name, just use the default
                pass
                
            # Create a scheduler job for this document job
            cursor.execute("""
                INSERT INTO ScheduledJobs (
                    JobName, JobType, TargetId, Description, CreatedBy, CreatedAt, IsActive
                )
                VALUES (?, ?, ?, 'Auto-created scheduler job', 'system', getutcdate(), 1)
            """, document_job_name, job_type, job_id)
            conn.commit()
            
            # Get the ID of the newly created scheduler job
            cursor.execute("SELECT @@IDENTITY")
            scheduled_job_id = cursor.fetchone()[0]
        else:
            scheduled_job_id = row[0]
        
        # Create schedule for the scheduled_job_id (not the document job_id)
        schedule_id = _create_schedule(cursor, scheduled_job_id, data)
        
        if not schedule_id:
            return jsonify({'error': 'Failed to create schedule'}), 500

        if zone:
            _set_schedule_zone(cursor, scheduled_job_id, schedule_id, zone)

        # Overlap rule: on unless the caller switched it off (nothing is stored
        # for "on", which is what a schedule without the setting means too).
        skip_if_running = _skip_setting(data.get('skip_if_running'))
        if not skip_if_running:
            _set_schedule_skip(cursor, scheduled_job_id, schedule_id, False)

        # Commit changes
        conn.commit()

        # Return the created schedule
        cursor.close()
        conn.close()

        return jsonify({
            'id': schedule_id,
            'job_id': job_id,  # Return the document job ID for consistency in the API
            'scheduled_job_id': scheduled_job_id,  # Also return the scheduled job ID for reference
            'type': data.get('type'),
            'is_active': data.get('is_active', True),
            'timezone': zone or None,
            'skip_if_running': skip_if_running,
        }), 201
        
    except Exception as e:
        logger.error(f"Error creating job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>/schedules/<int:schedule_id>', methods=['PUT'])
def update_job_schedule(job_id, schedule_id):
    """Update a job schedule"""
    try:
        print('Updating job schedule...', job_id, schedule_id)
        # Get request data
        data = request.json
        if not data:
            print('No data provided')
            return jsonify({'error': 'No data provided'}), 400
        
        print('Data:', data)
        
        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = 'document' AND TargetId = ?", job_id)
        row = cursor.fetchone()
        if not row:
            print('No scheduler job found for this document job')
            return jsonify({'error': 'No scheduler job found for this document job'}), 404
        
        scheduled_job_id = row[0]
        
        # Check if schedule exists and belongs to the job
        cursor.execute("""
        SELECT 1 FROM ScheduleDefinitions
        WHERE ScheduleId = ? AND ScheduledJobId = ?
        """, schedule_id, scheduled_job_id)
        
        if not cursor.fetchone():
            print('Schedule not found or does not belong to the specified job')
            return jsonify({'error': 'Schedule not found or does not belong to the specified job'}), 404
        
        # Build update query
        update_fields = []
        params = []
        
        # Interval parameters
        interval_mapping = {
            'IntervalSeconds': 'interval_seconds',
            'IntervalMinutes': 'interval_minutes', 
            'IntervalHours': 'interval_hours',
            'IntervalDays': 'interval_days',
            'IntervalWeeks': 'interval_weeks'
        }

        for db_column, json_key in interval_mapping.items():
            interval_value = data.get(json_key)
            if interval_value is not None:
                update_fields.append(f"{db_column} = ?")
                params.append(interval_value)
        
        # Cron expression
        cron_expression = data.get('cron_expression')
        if cron_expression:
            update_fields.append("CronExpression = ?")
            params.append(cron_expression)
        
        # Start and end dates — bind as datetime objects, never strings
        # (string binding makes SQL Server parse text with the connection's
        # language settings → error 241 on on-prem servers; see _bind_schedule_date)
        start_date = data.get('start_date')
        if start_date:
            update_fields.append("StartDate = ?")
            params.append(_bind_schedule_date_utc(start_date, data))

        end_date = data.get('end_date')
        if end_date:
            update_fields.append("EndDate = ?")
            params.append(_bind_schedule_date_utc(end_date, data))

        # Max runs
        max_runs = data.get('max_runs')
        if max_runs is not None:
            update_fields.append("MaxRuns = ?")
            params.append(max_runs)

        # Is active
        is_active = data.get('is_active')
        if is_active is not None:
            update_fields.append("IsActive = ?")
            params.append(is_active)

        # Add schedule_id to params
        params.append(schedule_id)

        # Update schedule if fields provided
        if update_fields:
            query = f"""
            UPDATE ScheduleDefinitions
            SET {', '.join(update_fields)}
            WHERE ScheduleId = ?
            """
            print(f'Running update query: {query}')
            cursor.execute(query, *params)
            conn.commit()

        # Return success
        cursor.close()
        conn.close()
        print(f'Schedule {schedule_id} updated successfully')
        return jsonify({'message': f'Schedule {schedule_id} updated successfully'})

    except Exception as e:
        print(f"Error updating job schedule: {str(e)}")
        logger.error(f"Error updating job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500


@scheduler_bp.route('/jobs/<int:job_id>/types/<string:job_type>/schedules/<int:schedule_id>', methods=['PUT'])
@api_key_or_session_required(min_role=2)
def update_job_schedule_by_type(job_id, job_type, schedule_id):
    """Update a job schedule"""
    try:
        print('Updating job schedule...', job_id, job_type, schedule_id)
        # Get request data
        data = request.json
        if not data:
            print('No data provided')
            return jsonify({'error': 'No data provided'}), 400
        
        print('Data:', data)
        
        # Connect to database
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = ? AND TargetId = ?", job_type, job_id)
        row = cursor.fetchone()
        if not row:
            print(f'No scheduler job found for this {job_type} job')
            return jsonify({'error': f'No scheduler job found for this {job_type} job'}), 404
        
        scheduled_job_id = row[0]
        
        # Check if schedule exists and belongs to the job
        cursor.execute("""
        SELECT 1 FROM ScheduleDefinitions
        WHERE ScheduleId = ? AND ScheduledJobId = ?
        """, schedule_id, scheduled_job_id)
        
        if not cursor.fetchone():
            print('Schedule not found or does not belong to the specified job')
            return jsonify({'error': 'Schedule not found or does not belong to the specified job'}), 404
        
        # Build update query
        update_fields = []
        params = []
        
        # Interval parameters
        interval_mapping = {
            'IntervalSeconds': 'interval_seconds',
            'IntervalMinutes': 'interval_minutes', 
            'IntervalHours': 'interval_hours',
            'IntervalDays': 'interval_days',
            'IntervalWeeks': 'interval_weeks'
        }

        for db_column, json_key in interval_mapping.items():
            interval_value = data.get(json_key)
            if interval_value is not None:
                update_fields.append(f"{db_column} = ?")
                params.append(interval_value)
        
        # Schedule type (interval, cron, date)
        schedule_type = data.get('schedule_type') or data.get('type')
        if schedule_type and schedule_type in ['interval', 'cron', 'date']:
            update_fields.append("ScheduleType = ?")
            params.append(schedule_type)
        
        # Cron expression
        cron_expression = data.get('cron_expression')
        if cron_expression:
            update_fields.append("CronExpression = ?")
            params.append(cron_expression)
        
        # Start and end dates — bind as datetime objects, never strings
        # (string binding makes SQL Server parse text with the connection's
        # language settings → error 241 on on-prem servers; see _bind_schedule_date)
        start_date = data.get('start_date')
        if start_date:
            update_fields.append("StartDate = ?")
            params.append(_bind_schedule_date_utc(start_date, data))

        end_date = data.get('end_date')
        if end_date:
            update_fields.append("EndDate = ?")
            params.append(_bind_schedule_date_utc(end_date, data))
        
        # Max runs
        max_runs = data.get('max_runs')
        if max_runs is not None:
            update_fields.append("MaxRuns = ?")
            params.append(max_runs)
        
        # Is active
        is_active = data.get('is_active')
        if is_active is not None:
            update_fields.append("IsActive = ?")
            params.append(is_active)
        
        # Add schedule_id to params
        params.append(schedule_id)
        
        # Update schedule if fields provided
        if update_fields:
            query = f"""
            UPDATE ScheduleDefinitions
            SET {', '.join(update_fields)}
            WHERE ScheduleId = ?
            """
            print(f'Running update query: {query}')
            cursor.execute(query, *params)
            conn.commit()

        # The schedule's own cron zone changes ONLY when the caller sends
        # 'timezone' explicitly ('' = back to the default, UTC) — an edit that
        # does not mention it never moves a schedule's firing time.
        if 'timezone' in data:
            zone, zone_error = _canonical_zone(data.get('timezone'))
            if zone_error:
                cursor.close()
                conn.close()
                return jsonify({'error': zone_error}), 400
            cursor.execute("SELECT ScheduleType FROM ScheduleDefinitions WHERE ScheduleId = ?", schedule_id)
            type_row = cursor.fetchone()
            _set_schedule_zone(cursor, scheduled_job_id, schedule_id,
                               zone if type_row and type_row[0] == 'cron' else '')
            conn.commit()

        # The overlap rule changes ONLY when the caller sends 'skip_if_running'
        # — an edit that does not mention it leaves the schedule's setting alone.
        if 'skip_if_running' in data:
            _set_schedule_skip(cursor, scheduled_job_id, schedule_id,
                               _skip_setting(data.get('skip_if_running')))
            conn.commit()

        # Return success
        cursor.close()
        conn.close()
        print(f'Schedule {schedule_id} updated successfully')
        return jsonify({'message': f'Schedule {schedule_id} updated successfully'})
        
    except Exception as e:
        print(f"Error updating job schedule: {str(e)}")
        logger.error(f"Error updating job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>/schedules/<int:schedule_id>', methods=['DELETE'])
def delete_job_schedule(job_id, schedule_id):
    """Delete a job schedule"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = 'document' AND TargetId = ?", job_id)
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'No scheduler job found for this document job'}), 404
        
        scheduled_job_id = row[0]
        
        # Check if schedule exists and belongs to the job
        cursor.execute("""
        SELECT 1 FROM ScheduleDefinitions
        WHERE ScheduleId = ? AND ScheduledJobId = ?
        """, schedule_id, scheduled_job_id)
        
        if not cursor.fetchone():
            return jsonify({'error': 'Schedule not found or does not belong to the specified job'}), 404
        
        # Delete the schedule from the database
        cursor.execute("DELETE FROM ScheduleDefinitions WHERE ScheduleId = ?", schedule_id)
        conn.commit()
        
        cursor.close()
        conn.close()
        
        # Note: The APScheduler job will be cleaned up on the next sync cycle
        # (orphan cleanup removes jobs with no matching DB record)
        
        return jsonify({'message': f'Schedule {schedule_id} deleted successfully'})
        
    except Exception as e:
        logger.error(f"Error deleting job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500
    

@scheduler_bp.route('/jobs/<int:job_id>/types/<string:job_type>/schedules/<int:schedule_id>', methods=['DELETE'])
@api_key_or_session_required(min_role=2)
def delete_job_schedule_by_type(job_id, job_type, schedule_id):
    """Delete a job schedule"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get the actual scheduler job ID for this document job
        cursor.execute("SELECT ScheduledJobId FROM ScheduledJobs WHERE JobType = ? AND TargetId = ?", job_type, job_id)
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': f'No scheduler job found for this {job_type} job'}), 404
        
        scheduled_job_id = row[0]
        
        # Check if schedule exists and belongs to the job
        cursor.execute("""
        SELECT 1 FROM ScheduleDefinitions
        WHERE ScheduleId = ? AND ScheduledJobId = ?
        """, schedule_id, scheduled_job_id)
        
        if not cursor.fetchone():
            return jsonify({'error': 'Schedule not found or does not belong to the specified job'}), 404
        
        # Delete the schedule from the database (and its own cron zone, if any)
        cursor.execute("DELETE FROM ScheduleDefinitions WHERE ScheduleId = ?", schedule_id)
        _set_schedule_zone(cursor, scheduled_job_id, schedule_id, '')
        _set_schedule_skip(cursor, scheduled_job_id, schedule_id, True)   # its overlap setting too
        conn.commit()

        cursor.close()
        conn.close()

        # Note: The APScheduler job will be cleaned up on the next sync cycle
        # (orphan cleanup removes jobs with no matching DB record)

        return jsonify({'message': f'Schedule {schedule_id} deleted successfully'})

    except Exception as e:
        logger.error(f"Error deleting job schedule: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/executions', methods=['GET'])
def get_executions():
    """Get execution history"""
    try:
        # Get query parameters
        job_id = request.args.get('job_id')
        schedule_id = request.args.get('schedule_id')
        status = request.args.get('status')
        limit = request.args.get('limit', 100, type=int)
        offset = request.args.get('offset', 0, type=int)
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Build query with filters
        query = """
        SELECT e.ExecutionId, e.ScheduleId, e.ScheduledJobId, e.StartTime, e.EndTime, e.Status,
               e.ResultMessage, e.ErrorDetails,
               j.JobName, j.JobType, j.TargetId
        FROM ScheduleExecutionHistory e
        JOIN ScheduledJobs j ON e.ScheduledJobId = j.ScheduledJobId
        WHERE 1=1
        """
        
        params = []
        
        if job_id:
            query += " AND e.ScheduledJobId = ?"
            params.append(job_id)
        
        if schedule_id:
            query += " AND e.ScheduleId = ?"
            params.append(schedule_id)
        
        if status:
            query += " AND e.Status = ?"
            params.append(status)
        
        # Add ordering and pagination
        query += " ORDER BY e.StartTime DESC OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
        params.extend([offset, limit])
        
        cursor.execute(query, *params)
        
        executions = []
        for row in cursor.fetchall():
            execution = {
                'id': row[0],
                'schedule_id': row[1],
                'job_id': row[2],
                'start_time': row[3].isoformat() if row[3] else None,
                'end_time': row[4].isoformat() if row[4] else None,
                'status': row[5],
                'result_message': row[6],
                'error_details': row[7],
                'job_name': row[8],
                'job_type': row[9],
                'target_id': row[10]
            }
            executions.append(execution)
        
        cursor.close()
        conn.close()
        
        return jsonify(executions)
        
    except Exception as e:
        logger.error(f"Error getting executions: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/run/<int:job_id>', methods=['POST'])
@api_key_or_session_required(min_role=2)
def run_job_now(job_id):
    """Run a job immediately.
    
    Accepts either a ScheduledJobId or a ScheduleDefinitions ID.
    First tries to find by ScheduledJobId; if not found, looks up
    the ScheduledJobId from the ScheduleDefinitions table.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        # Get job details - first try by ScheduledJobId
        query = """
        SELECT j.JobType, j.TargetId, j.JobName
        FROM ScheduledJobs j
        WHERE j.ScheduledJobId = ?
        """
        
        cursor.execute(query, job_id)
        
        row = cursor.fetchone()
        if not row:
            # Not found by ScheduledJobId — try looking up via ScheduleDefinitions ID
            # The caller may have passed a ScheduleDefinitions ID instead
            schedule_lookup_query = """
            SELECT j.ScheduledJobId, j.JobType, j.TargetId, j.JobName
            FROM ScheduleDefinitions sd
            JOIN ScheduledJobs j ON j.ScheduledJobId = sd.ScheduledJobId
            WHERE sd.ScheduleId = ?
            """
            cursor.execute(schedule_lookup_query, job_id)
            schedule_row = cursor.fetchone()
            if not schedule_row:
                return jsonify({'error': 'Job not found'}), 404
            # Use the resolved ScheduledJobId for the rest of the function
            job_id = schedule_row[0]
            job_type, target_id, job_name = schedule_row[1], schedule_row[2], schedule_row[3]
        else:
            job_type, target_id, job_name = row
        
        # Get job parameters
        params_query = """
        SELECT ParameterName, ParameterValue, ParameterType
        FROM ScheduledJobParameters
        WHERE ScheduledJobId = ?
        """
        
        cursor.execute(params_query, job_id)
        
        parameters = {}
        for row in cursor.fetchall():
            param_name, param_value, param_type = row
            
            # Convert parameter value based on type
            if param_type == 'int':
                param_value = int(param_value) if param_value else None
            elif param_type == 'float':
                param_value = float(param_value) if param_value else None
            elif param_type == 'bool':
                param_value = param_value.lower() in ('true', '1', 'yes') if param_value else False
            elif param_type == 'json':
                param_value = json.loads(param_value) if param_value else None
            
            parameters[param_name] = param_value
        
        # Create a one-time schedule for immediate execution
        schedule_query = """
        INSERT INTO ScheduleDefinitions (
            ScheduledJobId, ScheduleType, StartDate, IsActive
        )
        VALUES (?, 'date', getutcdate(), 1)
        """
        
        cursor.execute(schedule_query, job_id)
        conn.commit()
        
        # Get the ID of the created schedule
        cursor.execute("SELECT @@IDENTITY")
        schedule_id = cursor.fetchone()[0]
        
        # Create execution record
        execution_query = """
        INSERT INTO ScheduleExecutionHistory (
            ScheduleId, ScheduledJobId, StartTime, Status
        )
        VALUES (?, ?, getutcdate(), 'pending')
        """
        
        cursor.execute(execution_query, schedule_id, job_id)
        conn.commit()
        
        # Get the ID of the created execution record
        cursor.execute("SELECT @@IDENTITY")
        execution_id = cursor.fetchone()[0]
        
        cursor.close()
        conn.close()
        
        # Call the appropriate API endpoint based on job type
        api_base_url = current_app.config.get('API_BASE_URL', f"http://localhost:{os.getenv('HOST_PORT', '5001')}")
        
        auth_headers = {'X-API-Key': os.getenv('API_KEY', '')}

        # Portal-workflow / Command-Center jobs may take minutes (browser automation, agent
        # turns). Fire them in a background thread so the HTTP request returns immediately and
        # finalize the execution record asynchronously when the work completes.
        if job_type in ('portal_workflow', 'command_center'):
            import threading

            def _finish_async(exec_id, status, message):
                try:
                    c = get_db_connection()
                    cur = c.cursor()
                    set_tenant_context(cur)
                    cur.execute(
                        "UPDATE ScheduleExecutionHistory SET Status = ?, EndTime = getutcdate(), ResultMessage = ? WHERE ExecutionId = ?",
                        status, message, exec_id)
                    c.commit()
                    cur.close()
                    c.close()
                except Exception as _e:
                    logger.error(f"run_job_now: failed to finalize execution {exec_id}: {_e}")

            def _run_async():
                try:
                    if job_type == 'portal_workflow':
                        slug = parameters.get('workflow_slug') or target_id
                        owner = parameters.get('user_id') or parameters.get('owner_id')
                        api_url = f"{api_base_url}/api/portal-workflows/internal/run"
                        payload = {
                            'slug': slug,
                            'user_id': owner,
                            'initiator': 'manual',
                            'email_after': str(parameters.get('email_after') or '0'),
                        }
                        resp = requests.post(api_url, json=payload, headers=auth_headers, timeout=1500)
                    else:
                        from CommonUtils import get_command_center_api_base_url
                        api_url = f"{get_command_center_api_base_url()}/api/scheduled/run"
                        user_context = {
                            'user_id': parameters.get('user_id'),
                            'tenant_id': parameters.get('tenant_id'),
                            'role': parameters.get('role'),
                            'username': parameters.get('username'),
                            'name': parameters.get('name'),
                            'email': parameters.get('user_email'),
                        }
                        payload = {
                            'prompt': parameters.get('prompt'),
                            'task_name': parameters.get('task_name') or job_name,
                            'user_context': user_context,
                            'agent_id': parameters.get('agent_id') or None,
                            'agent_name': parameters.get('agent_name') or None,
                            'job_id': job_id,
                        }
                        resp = requests.post(api_url, json=payload, headers=auth_headers, timeout=600)
                    ok = resp.status_code == 200
                    msg = f"Manual run {'succeeded' if ok else 'failed'} ({resp.status_code}). {resp.text[:400]}"
                    _finish_async(execution_id, 'completed' if ok else 'failed', msg)
                except Exception as _e:
                    _finish_async(execution_id, 'failed', f"Manual run error: {_e}")

            threading.Thread(target=_run_async, daemon=True, name=f"manual-run-{job_id}").start()
            return jsonify({
                'success': True,
                'status': 'accepted',
                'message': f'Job {job_id} ({job_name}) run started',
                'execution_id': execution_id,
            }), 202

        if job_type == 'document':
            # Document job
            api_url = f"{api_base_url}/api/document_processor/job/{target_id}/run"
            response = requests.post(api_url, headers=auth_headers)

        elif job_type == 'agent':
            # Agent job
            api_url = f"{api_base_url}/chat/general"
            prompt = parameters.get('prompt', 'Run scheduled task')
            payload = {
                'agent_id': target_id,
                'prompt': prompt,
                'hist': '[]'  # Empty history for scheduled runs
            }
            response = requests.post(api_url, json=payload, headers=auth_headers)

        elif job_type == 'workflow':
            # Workflow job
            api_url = f"{api_base_url}/api/workflow/run"
            payload = {
                'workflow_id': target_id,
                'initiator': 'api',
                'variables': _without_schedule_zones(parameters)
            }
            response = requests.post(api_url, json=payload, headers=auth_headers)
            
        else:
            return jsonify({'error': f'Unsupported job type: {job_type}'}), 400
        
        # Update execution record
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Set tenant context
        set_tenant_context(cursor)
        
        update_query = """
        UPDATE ScheduleExecutionHistory
        SET Status = ?, EndTime = getutcdate(), ResultMessage = ?
        WHERE ExecutionId = ?
        """
        
        if response.status_code == 200:
            status = 'completed'
            result_message = f"Job executed successfully. Response: {response.text[:500]}..."
        else:
            status = 'failed'
            result_message = f"Job execution failed. Response: {response.status_code} - {response.text[:500]}..."
        
        cursor.execute(update_query, status, result_message, execution_id)
        conn.commit()
        
        cursor.close()
        conn.close()
        
        return jsonify({
            'message': f'Job {job_id} ({job_name}) executed successfully',
            'execution_id': execution_id,
            'response': response.json() if response.status_code == 200 else None
        })
        
    except Exception as e:
        logger.error(f"Error running job: {str(e)}")
        return jsonify({'error': str(e)}), 500

@scheduler_bp.route('/jobs/<int:job_id>/run-once', methods=['POST'])
@api_key_or_session_required(min_role=2)
def queue_job_run_once(job_id):
    """Queue ONE immediate run of an existing scheduled job THROUGH the engine.

    Inserts a one-shot 'date' ScheduleDefinitions row ~30s out; the engine's
    next poll picks it up (misfire grace 60s covers the poll gap), fires it via
    the SAME executor a scheduled fire uses, records ScheduleExecutionHistory,
    and consumes the row. Unlike POST /run/<id> — which dispatches inline and
    supports only the job types it predates — this works for EVERY type the
    engine executes (agent_session, automation, view_refresh, view_email,
    portal_workflow, ...) and cannot double-fire.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        set_tenant_context(cursor)

        cursor.execute(
            "SELECT JobName, JobType, IsActive FROM ScheduledJobs WHERE ScheduledJobId = ?",
            job_id)
        row = cursor.fetchone()
        if not row:
            return jsonify({'error': 'Job not found'}), 404
        job_name, job_type, is_active = row[0], row[1], bool(row[2])
        if not is_active:
            # The engine only fires active jobs — a queued row on a paused job
            # would sit inert past its misfire grace and never run.
            return jsonify({'error': 'Job is paused — resume it before running.'}), 409

        cursor.execute(
            """INSERT INTO ScheduleDefinitions (ScheduledJobId, ScheduleType, StartDate, IsActive)
               VALUES (?, 'date', DATEADD(second, 30, getutcdate()), 1)""",
            job_id)
        conn.commit()
        cursor.execute("SELECT @@IDENTITY")
        schedule_id = int(cursor.fetchone()[0])
        cursor.close()
        conn.close()

        return jsonify({
            'queued': True,
            'job_id': job_id,
            'job_name': job_name,
            'job_type': job_type,
            'schedule_id': schedule_id,
            'note': 'The engine fires it on its next poll (within about a minute).',
        }), 202

    except Exception as e:
        logger.error(f"Error queuing run-once for job {job_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500

# Helper functions

def _parse_datetime_string(datetime_str):
    """
    Parse a datetime string with multiple format support.
    
    Args:
        datetime_str: String representation of datetime
        
    Returns:
        datetime object or None if parsing fails
    """
    if not datetime_str:
        return None
        
    # Common datetime formats to try
    formats = [
        '%Y-%m-%dT%H:%M:%S',      # ISO format: 2025-06-27T20:05:00
        '%Y-%m-%dT%H:%M',         # ISO format without seconds: 2025-06-27T20:05
        '%Y-%m-%d %H:%M:%S',      # Space separated with seconds: 2025-06-27 20:05:00
        '%Y-%m-%d %H:%M',         # Space separated: 2025-06-27 20:05
        '%Y-%m-%dT%H:%M:%S.%f',   # ISO with microseconds: 2025-06-27T20:05:00.123456
        '%Y-%m-%d',               # Date only: 2025-06-27 (midnight)
        '%m/%d/%Y %H:%M',         # US format with time: 06/27/2025 20:05
        '%m/%d/%Y',               # US format date only: 06/27/2025
    ]

    for fmt in formats:
        try:
            return datetime.strptime(datetime_str, fmt)
        except ValueError:
            continue

    # If all formats fail, log the error and return None
    logger.error(f"Unable to parse datetime string: {datetime_str}")
    return None


def _bind_schedule_date(value):
    """Convert an incoming start/end date to a Python datetime for SQL binding.

    Passing a STRING makes SQL Server parse it with the connection's
    language/DATEFORMAT settings — on-prem servers with non-us_english logins
    throw error 241 on formats that work fine in dev (and the datetime-local
    "YYYY-MM-DDTHH:MM" the UI sends has no seconds, so it doesn't qualify for
    the safe ISO literal rule on legacy DATETIME columns). A bound datetime
    OBJECT goes over the wire as a native type — no server-side text parsing,
    immune to language settings and to DATETIME vs DATETIME2 differences.

    Falls back to the original value when unparseable (same behavior as
    before for formats we don't recognize).
    """
    if isinstance(value, datetime):
        return value
    parsed = _parse_datetime_string(value)
    return parsed if parsed is not None else value


def _bind_schedule_date_utc(value, request_data):
    """_bind_schedule_date + the SAME local->UTC conversion the CREATE path
    does (timezone-bug fix, 2026-08-08): the monitor page sends naive
    browser-LOCAL wall time plus `timezone_offset` (minutes, from JS
    getTimezoneOffset()) on BOTH create and update — but the update routes
    used to drop the offset and store local wall-clock into the UTC column,
    so every edit-save shifted the schedule (4h early in EDT) even when only
    toggling is_active. Gated on field-presence exactly like
    _create_schedule: service callers that POST true-UTC strings without
    `timezone_offset` (agent/automations seams) are untouched.
    """
    if isinstance(value, datetime):
        return value
    parsed = _parse_datetime_string(value)
    if parsed is None:
        return value
    if 'timezone_offset' in (request_data or {}):
        try:
            return parsed + timedelta(
                minutes=int(request_data.get('timezone_offset') or 0))
        except (TypeError, ValueError):
            return parsed
    return parsed


# ── Per-schedule cron zone (2026-10-09) ─────────────────────────────────────
# A cron schedule fires in the zone the person meant, not in UTC. The Workflow
# Monitor keeps ONE scheduler job per workflow, and job parameters are shared
# by all of its schedules, so the zone is stored per schedule as the job
# parameter "timezone@<ScheduleId>" — the key job_scheduler.SCHEDULE_TZ_PREFIX
# reads before the job-level "timezone". Schedules without one keep firing
# exactly as before (UTC).
_SCHEDULE_TZ_PREFIX = "timezone@"


def _canonical_zone(value):
    """(zone, error) for a requested cron zone: ('', None) when none was given,
    (None, message) when the engine could not fire in it."""
    zone = str(value or "").strip()
    if not zone:
        return "", None
    try:
        from schedule_tz import to_tzinfo
    except Exception:
        return None, "time zones are not available on this install"
    if to_tzinfo(zone) is None:
        return None, (f"unknown time zone '{zone}' — use an IANA name such as "
                      "America/Toronto, 'UTC', or an offset such as 'UTC-05:00'")
    return zone, None


def _set_schedule_zone(cursor, scheduled_job_id, schedule_id, zone):
    """Store (or, with zone='', remove) one schedule's own cron zone."""
    name = f"{_SCHEDULE_TZ_PREFIX}{int(schedule_id)}"
    cursor.execute("DELETE FROM ScheduledJobParameters WHERE ScheduledJobId = ? AND ParameterName = ?",
                   int(scheduled_job_id), name)
    if zone:
        cursor.execute("""INSERT INTO ScheduledJobParameters
                          (ScheduledJobId, ParameterName, ParameterValue, ParameterType)
                          VALUES (?, ?, ?, 'string')""", int(scheduled_job_id), name, zone)


def _schedule_zones(cursor, scheduled_job_ids):
    """{(job_id, schedule_id): zone} for per-schedule zones and
    {(job_id, None): zone} for job-level ones, for the given jobs."""
    ids = sorted({int(j) for j in scheduled_job_ids if j is not None})
    zones = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        cursor.execute(
            "SELECT ScheduledJobId, ParameterName, ParameterValue FROM ScheduledJobParameters "
            f"WHERE ScheduledJobId IN ({','.join('?' * len(chunk))}) "
            "AND (ParameterName = 'timezone' OR ParameterName LIKE 'timezone@%')", *chunk)
        for job_id, pname, pvalue in cursor.fetchall():
            if not pvalue:
                continue
            if pname == 'timezone':
                zones[(int(job_id), None)] = str(pvalue)
            else:
                try:
                    zones[(int(job_id), int(str(pname)[len(_SCHEDULE_TZ_PREFIX):]))] = str(pvalue)
                except ValueError:
                    pass
    return zones


def _zone_for(zones, scheduled_job_id, schedule_id):
    """The zone a schedule's cron fires in (None = the engine default, UTC)."""
    return (zones.get((int(scheduled_job_id), int(schedule_id)))
            or zones.get((int(scheduled_job_id), None)))


def _without_schedule_zones(parameters):
    """Job parameters minus the scheduler's own per-schedule keys (zone, overlap
    rule) — what a workflow run receives as variables (same rule as the engine)."""
    return {k: v for k, v in (parameters or {}).items()
            if not str(k).startswith((_SCHEDULE_TZ_PREFIX, _SCHEDULE_SKIP_PREFIX))}


# ── Scheduled runs do not overlap (2026-12-10) ──────────────────────────────
# A scheduled workflow run is skipped while the previous run of that workflow
# is still in progress (schedule_overlap.py). It is a setting of each schedule,
# ON unless switched off, stored like the zone: job parameter
# "skip_if_running@<ScheduleId>" = "false" — the key
# job_scheduler.SCHEDULE_SKIP_PREFIX reads. No parameter means ON, so nothing
# is written for the usual case and older schedules need no data change.
_SCHEDULE_SKIP_PREFIX = "skip_if_running@"
_SKIP_OFF_VALUES = {"false", "0", "no", "off"}


def _skip_setting(value):
    """A request's 'skip_if_running' as True/False (anything but an explicit
    off is on: the rule is the default)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    return str(value).strip().lower() not in _SKIP_OFF_VALUES


def _set_schedule_skip(cursor, scheduled_job_id, schedule_id, skip_if_running):
    """Store one schedule's overlap setting: a row only when it is switched
    off; switching it back on (or deleting the schedule) removes the row."""
    name = f"{_SCHEDULE_SKIP_PREFIX}{int(schedule_id)}"
    cursor.execute("DELETE FROM ScheduledJobParameters WHERE ScheduledJobId = ? AND ParameterName = ?",
                   int(scheduled_job_id), name)
    if not skip_if_running:
        cursor.execute("""INSERT INTO ScheduledJobParameters
                          (ScheduledJobId, ParameterName, ParameterValue, ParameterType)
                          VALUES (?, ?, ?, 'string')""", int(scheduled_job_id), name, 'false')


def _schedules_allowing_overlap(cursor, scheduled_job_ids):
    """{(job_id, schedule_id)} of the schedules whose overlap rule is switched off."""
    ids = sorted({int(j) for j in scheduled_job_ids if j is not None})
    off = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        cursor.execute(
            "SELECT ScheduledJobId, ParameterName, ParameterValue FROM ScheduledJobParameters "
            f"WHERE ScheduledJobId IN ({','.join('?' * len(chunk))}) "
            "AND ParameterName LIKE 'skip[_]if[_]running@%'", *chunk)
        for job_id, pname, pvalue in cursor.fetchall():
            pname = str(pname)
            if not pname.startswith(_SCHEDULE_SKIP_PREFIX):
                continue
            if str(pvalue or '').strip().lower() not in _SKIP_OFF_VALUES:
                continue
            try:
                off.add((int(job_id), int(pname[len(_SCHEDULE_SKIP_PREFIX):])))
            except ValueError:
                pass
    return off


def _last_skips(cursor, schedule_ids):
    """{schedule_id: {'time', 'message'}} for the schedules whose most recent
    recorded run was skipped — so the schedule list can say so. A schedule whose
    latest run started (or failed) is not in the result."""
    ids = sorted({int(s) for s in schedule_ids if s is not None})
    out = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        cursor.execute(
            "SELECT e.ScheduleId, e.StartTime, e.Status, e.ResultMessage "
            "FROM ScheduleExecutionHistory e "
            "JOIN (SELECT ScheduleId, MAX(ExecutionId) AS LastId FROM ScheduleExecutionHistory "
            f"      WHERE ScheduleId IN ({','.join('?' * len(chunk))}) GROUP BY ScheduleId) l "
            "  ON l.LastId = e.ExecutionId", *chunk)
        for schedule_id, start_time, status, message in cursor.fetchall():
            if str(status or '').lower() != 'skipped':
                continue
            out[int(schedule_id)] = {
                'time': start_time.isoformat() if hasattr(start_time, 'isoformat') else start_time,
                'message': message,
            }
    return out


def _create_schedule(cursor, job_id, schedule_data):
    """
    Create a schedule in the database.
    
    Args:
        cursor: Database cursor
        job_id: ID of the job
        schedule_data: Dictionary with schedule details
        
    Returns:
        ID of the created schedule or None if failed
    """
    print('Creating job schedule...', job_id)
    print('Schedule Data:', schedule_data)
    schedule_type = schedule_data.get('type')
    if not schedule_type or schedule_type not in ['interval', 'cron', 'date']:
        logger.error(f"Invalid schedule type: {schedule_type}")
        return None
    
    # Schedule fields
    fields = ['ScheduledJobId', 'ScheduleType']
    values = [job_id, schedule_type]
    
    # Interval parameters
    if schedule_type == 'interval':
        interval_seconds = schedule_data.get('interval_seconds')
        if interval_seconds is not None:
            fields.append('IntervalSeconds')
            values.append(interval_seconds)
        
        interval_minutes = schedule_data.get('interval_minutes')
        if interval_minutes is not None:
            fields.append('IntervalMinutes')
            values.append(interval_minutes)
        
        interval_hours = schedule_data.get('interval_hours')
        if interval_hours is not None:
            fields.append('IntervalHours')
            values.append(interval_hours)
        
        interval_days = schedule_data.get('interval_days')
        if interval_days is not None:
            fields.append('IntervalDays')
            values.append(interval_days)
        
        interval_weeks = schedule_data.get('interval_weeks')
        if interval_weeks is not None:
            fields.append('IntervalWeeks')
            values.append(interval_weeks)
    
    # Cron parameters
    elif schedule_type == 'cron':
        cron_expression = schedule_data.get('cron_expression')
        if cron_expression and is_valid_cron(cron_expression):
            fields.append('CronExpression')
            values.append(cron_expression)
        else:
            logger.error(f"Invalid cron expression: {cron_expression}")
            return None
        
    start_date = None

    # If datetime strings and timezone offset are provided
    if 'start_date' in schedule_data and schedule_data.get('start_date'):
        # Parse the local datetime string
        start_date_str = schedule_data.get('start_date')
        
        try:
            # Bind a datetime OBJECT, never a string — string binding makes SQL
            # Server parse text with the connection's language settings (error
            # 241 on on-prem servers). See _bind_schedule_date.
            if isinstance(start_date_str, datetime):
                start_date = start_date_str
            else:
                # Parse datetime string using the helper function
                local_dt = _parse_datetime_string(start_date_str)

                if local_dt is None:
                    logger.error(f"Failed to parse start_date: {start_date_str}")
                    start_date = start_date_str  # Use as-is if parsing fails
                else:
                    if 'timezone_offset' in schedule_data:
                        # Convert to UTC by adding the offset (which is negative for positive timezone differences)
                        start_date = local_dt + timedelta(minutes=schedule_data.get('timezone_offset', 0))
                    else:
                        # Use as-is if no timezone provided
                        start_date = local_dt
        except Exception as e:
            logger.error(f"Error processing start date: {str(e)}")
            start_date = start_date_str  # Use as-is if parsing fails

        fields.append('StartDate')
        values.append(start_date)

    end_date = None

    # If datetime strings and timezone offset are provided
    if 'end_date' in schedule_data and schedule_data.get('end_date'):
        end_date_str = schedule_data.get('end_date')
        
        try:
            # Bind a datetime OBJECT, never a string (see StartDate above).
            if isinstance(end_date_str, datetime):
                end_date = end_date_str
            else:
                # Parse datetime string using the helper function
                local_dt = _parse_datetime_string(end_date_str)

                if local_dt is None:
                    logger.error(f"Failed to parse end_date: {end_date_str}")
                    end_date = end_date_str  # Use as-is if parsing fails
                else:
                    if 'timezone_offset' in schedule_data:
                        # Convert to UTC by adding the offset
                        end_date = local_dt + timedelta(minutes=schedule_data.get('timezone_offset', 0))
                    else:
                        # Use as-is if no timezone provided
                        end_date = local_dt
        except Exception as e:
            logger.error(f"Error processing end date: {str(e)}")
            end_date = end_date_str  # Use as-is if parsing fails

        fields.append('EndDate')
        values.append(end_date)
    
    # Max runs
    max_runs = schedule_data.get('max_runs')
    if max_runs is not None:
        fields.append('MaxRuns')
        values.append(max_runs)
    
    # Is active
    is_active = schedule_data.get('is_active', True)
    fields.append('IsActive')
    values.append(is_active)
    
    # Create schedule
    query = f"""
    INSERT INTO ScheduleDefinitions (
        {', '.join(fields)}
    )
    VALUES ({', '.join(['?'] * len(values))})
    """
    print(query, *values)
    cursor.execute(query, *values)
    cursor.execute("SELECT @@IDENTITY")
    schedule_id = cursor.fetchone()[0]
    
    return schedule_id

def _update_schedule(cursor, schedule_id, schedule_data):
    """
    Update a schedule in the database.
    
    Args:
        cursor: Database cursor
        schedule_id: ID of the schedule to update
        schedule_data: Dictionary with schedule details
        
    Returns:
        True if successful, False if failed
    """
    print('Updating schedule...', schedule_id)
    print('Schedule Data:', schedule_data)
    
    # Check if schedule exists
    cursor.execute("SELECT ScheduleType FROM ScheduleDefinitions WHERE ScheduleId = ?", schedule_id)
    existing_row = cursor.fetchone()
    if not existing_row:
        logger.error(f"Schedule {schedule_id} not found")
        return False
    
    current_schedule_type = existing_row[0]
    
    # Get the new schedule type, defaulting to current if not provided
    schedule_type = schedule_data.get('type', current_schedule_type)
    if schedule_type not in ['interval', 'cron', 'date']:
        logger.error(f"Invalid schedule type: {schedule_type}")
        return False
    
    # Build update fields and values
    update_fields = []
    values = []
    
    # Update schedule type if provided
    if 'type' in schedule_data:
        update_fields.append('ScheduleType = ?')
        values.append(schedule_type)
    
    # Clear interval fields when not interval type
    if schedule_type != 'interval':
        # Clear all interval fields if schedule type is not interval
        update_fields.extend([
            'IntervalSeconds = NULL',
            'IntervalMinutes = NULL', 
            'IntervalHours = NULL',
            'IntervalDays = NULL',
            'IntervalWeeks = NULL'
        ])
    
    # Clear cron field if not cron type
    if schedule_type != 'cron':
        update_fields.append('CronExpression = NULL')
    
    # Interval parameters - clear unused interval fields and set the ones provided
    if schedule_type == 'interval':
        # Check if any interval fields are being updated
        interval_fields_being_updated = [key for key in schedule_data.keys() if key.startswith('interval_')]
        
        if interval_fields_being_updated:
            # Clear interval fields that are NOT being updated to ensure old values are removed
            interval_field_mapping = {
                'interval_seconds': 'IntervalSeconds',
                'interval_minutes': 'IntervalMinutes',
                'interval_hours': 'IntervalHours', 
                'interval_days': 'IntervalDays',
                'interval_weeks': 'IntervalWeeks'
            }
            
            for json_key, db_column in interval_field_mapping.items():
                if json_key not in schedule_data:
                    # Clear fields that are not being updated
                    update_fields.append(f'{db_column} = NULL')
        
        # Set the interval fields that are provided
        interval_seconds = schedule_data.get('interval_seconds')
        if interval_seconds is not None:
            update_fields.append('IntervalSeconds = ?')
            values.append(interval_seconds)
        
        interval_minutes = schedule_data.get('interval_minutes')
        if interval_minutes is not None:
            update_fields.append('IntervalMinutes = ?')
            values.append(interval_minutes)
        
        interval_hours = schedule_data.get('interval_hours')
        if interval_hours is not None:
            update_fields.append('IntervalHours = ?')
            values.append(interval_hours)
        
        interval_days = schedule_data.get('interval_days')
        if interval_days is not None:
            update_fields.append('IntervalDays = ?')
            values.append(interval_days)
        
        interval_weeks = schedule_data.get('interval_weeks')
        if interval_weeks is not None:
            update_fields.append('IntervalWeeks = ?')
            values.append(interval_weeks)
    
    # Cron parameters
    elif schedule_type == 'cron':
        cron_expression = schedule_data.get('cron_expression')
        if cron_expression and is_valid_cron(cron_expression):
            update_fields.append('CronExpression = ?')
            values.append(cron_expression)
        elif cron_expression:  # Only fail if cron_expression was provided but invalid
            logger.error(f"Invalid cron expression: {cron_expression}")
            return False
    
    # Start date handling
    if 'start_date' in schedule_data:
        start_date = None
        start_date_str = schedule_data.get('start_date')
        
        if start_date_str:
            try:
                # If it's already a datetime object, convert to string
                if isinstance(start_date_str, datetime):
                    start_date = start_date_str.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    # Parse datetime string using the helper function
                    local_dt = _parse_datetime_string(start_date_str)
                    
                    if local_dt is None:
                        logger.error(f"Failed to parse start_date: {start_date_str}")
                        start_date = start_date_str  # Use as-is if parsing fails
                    else:
                        if 'timezone_offset' in schedule_data:
                            # Convert to UTC by adding the offset (which is negative for positive timezone differences)
                            utc_dt = local_dt + timedelta(minutes=schedule_data.get('timezone_offset', 0))
                            start_date = utc_dt.strftime('%Y-%m-%d %H:%M:%S')
                        else:
                            # Use as-is if no timezone provided
                            start_date = local_dt.strftime('%Y-%m-%d %H:%M:%S')
            except Exception as e:
                logger.error(f"Error processing start date: {str(e)}")
                start_date = start_date_str  # Use as-is if parsing fails
        
        update_fields.append('StartDate = ?')
        values.append(start_date)
    
    # End date handling
    if 'end_date' in schedule_data:
        end_date = None
        end_date_str = schedule_data.get('end_date')
        
        if end_date_str:
            try:
                # If it's already a datetime object, convert to string
                if isinstance(end_date_str, datetime):
                    end_date = end_date_str.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    # Parse datetime string using the helper function
                    local_dt = _parse_datetime_string(end_date_str)
                    
                    if local_dt is None:
                        logger.error(f"Failed to parse end_date: {end_date_str}")
                        end_date = end_date_str  # Use as-is if parsing fails
                    else:
                        if 'timezone_offset' in schedule_data:
                            # Convert to UTC by adding the offset
                            utc_dt = local_dt + timedelta(minutes=schedule_data.get('timezone_offset', 0))
                            end_date = utc_dt.strftime('%Y-%m-%d %H:%M:%S')
                        else:
                            # Use as-is if no timezone provided
                            end_date = local_dt.strftime('%Y-%m-%d %H:%M:%S')
            except Exception as e:
                logger.error(f"Error processing end date: {str(e)}")
                end_date = end_date_str  # Use as-is if parsing fails
        
        update_fields.append('EndDate = ?')
        values.append(end_date)
    
    # Max runs
    if 'max_runs' in schedule_data:
        max_runs = schedule_data.get('max_runs')
        update_fields.append('MaxRuns = ?')
        values.append(max_runs)
    
    # Is active
    if 'is_active' in schedule_data:
        is_active = schedule_data.get('is_active')
        update_fields.append('IsActive = ?')
        values.append(is_active)
    
    # Add schedule_id to values for WHERE clause
    values.append(schedule_id)
    
    # Update schedule if there are fields to update
    if update_fields:
        query = f"""
        UPDATE ScheduleDefinitions
        SET {', '.join(update_fields)}
        WHERE ScheduleId = ?
        """
        print(f'Update query: {query}')
        print(f'Values: {values}')
        cursor.execute(query, *values)
        return True
    else:
        logger.warning(f"No fields to update for schedule {schedule_id}")
        return True  # Consider no updates as success