"""
The Agent's brain — Claude Agent SDK wiring.

A0 design: stateless service, disk-persisted sessions. Each chat turn runs
one `query(prompt, options(resume=session_id))`; the SDK persists the session
under data/agent/claude/ and returns the session id on the ResultMessage,
which the UI carries to the next turn. No in-memory client lifecycle to leak.

Lockdown posture (A0, read-only):
- tools=[] removes every built-in tool (no Bash/Read/Write on the server)
- only the in-process aihub MCP tools are exposed and pre-approved
- permission_mode="dontAsk" denies anything not pre-approved
- setting_sources=[] so nothing from ~/.claude on the host leaks in
"""

import json
import os
import re
from typing import AsyncIterator, Optional

from agent_config import (
    AGENT_MODEL, AGENT_MAX_TURNS, CLAUDE_CONFIG_DIR, DATA_DIR, WORKSPACE_DIR,
    ensure_anthropic_key, email_tools_enabled, logger,
    codename_prompt_line, display_model, mask_model_ids, note_context_1m_refused,
)
from platform_tools import AIHUB_TOOLS, CURRENT_USER, reset_coverage
from authoring_tools import AUTHORING_TOOLS
from code_tools import CODE_TOOLS
from work_tools import WORK_TOOLS
from views_tools import VIEWS_TOOLS
from integration_tools import INTEGRATION_TOOLS
from file_tools import FILE_TOOLS
from document_tools import DOCUMENT_TOOLS
from portal_tools import PORTAL_TOOLS
from email_tools import EMAIL_TOOLS
from agent_builder_tools import AGENT_BUILDER_TOOLS
from web_tools import WEB_TOOLS
from export_tools import EXPORT_TOOLS
from map_tools import MAP_TOOLS
from image_tools import IMAGE_TOOLS
from connection_tools import CONNECTION_TOOLS
from workflow_tools import WORKFLOW_TOOLS
from workflow_file_tools import WORKFLOW_FILE_TOOLS
from result_size import RESULT_TOOLS, declare_whole_results

from claude_agent_sdk import (
    ClaudeAgentOptions, query, create_sdk_mcp_server,
    AssistantMessage, SystemMessage, ResultMessage,
)
try:  # tool results ride on UserMessage blocks; import defensively across SDK versions
    from claude_agent_sdk import UserMessage, ToolResultBlock
except ImportError:  # pragma: no cover
    UserMessage = ToolResultBlock = None

# ---------------------------------------------------------------------------
# Per-session in-flight registry (deferred-results-to-chat, 2026-08-22).
# A scheduled/delayed run may RESUME the chat session it was asked from, which
# makes two writers on one SDK transcript possible. run_turn marks the session
# it is driving; main.py /api/run resumes only an IDLE session (else it falls
# back to the old fresh-session + My Work FYI), and /api/chat waits (bounded)
# for an in-flight deferred run on the same conversation. Counter-based so
# nested mark/clear pairs are safe; stale marks self-expire (crash safety).
# ---------------------------------------------------------------------------
import time as _time

_INFLIGHT: dict = {}          # session_id -> [count, last_mark_monotonic]
INFLIGHT_STALE_SECONDS = int(os.getenv("AGENT_INFLIGHT_STALE_SECONDS", "7200"))


def mark_inflight(session_id: Optional[str]) -> None:
    if not session_id:
        return
    ent = _INFLIGHT.setdefault(session_id, [0, 0.0])
    ent[0] += 1
    ent[1] = _time.monotonic()


def clear_inflight(session_id: Optional[str]) -> None:
    if not session_id:
        return
    ent = _INFLIGHT.get(session_id)
    if not ent:
        return
    ent[0] -= 1
    if ent[0] <= 0:
        _INFLIGHT.pop(session_id, None)


def is_inflight(session_id: Optional[str]) -> bool:
    if not session_id:
        return False
    ent = _INFLIGHT.get(session_id)
    if not ent or ent[0] <= 0:
        return False
    if _time.monotonic() - ent[1] > INFLIGHT_STALE_SECONDS:
        _INFLIGHT.pop(session_id, None)   # a crashed turn must never wedge a chat
        return False
    return True


# Session version (2026-08-23, hand-back bridge): a per-conversation counter
# bumped whenever something OTHER than the user's own turn appends to it (a
# portal-run update, a deferred scheduled result). The UI polls
# GET /api/chat/version while a conversation is open and re-renders on change
# — the live-update channel the Level-1 "replay on open" design lacked.
_SESSION_VERSION: dict = {}   # session_id -> int (in-memory; resets on restart)


def bump_session_version(session_id: Optional[str]) -> int:
    if not session_id:
        return 0
    _SESSION_VERSION[session_id] = _SESSION_VERSION.get(session_id, 0) + 1
    return _SESSION_VERSION[session_id]


def session_version(session_id: Optional[str]) -> int:
    return _SESSION_VERSION.get(session_id or "", 0)

# Document tools are additive and reversible: flip AGENT_DOCUMENT_TOOLS=false to
# ship without them (reverts to the pre-tool, automation-only ingest behavior).
_DOCUMENT_TOOLS_ON = os.getenv("AGENT_DOCUMENT_TOOLS", "true").lower() == "true"

# Portal tools bridge the SAME Browser Use machinery CC's portal tools drive.
# Two switches: AGENT_PORTAL_TOOLS (agent-local kill switch) and the platform's
# BROWSER_USE_ENABLED (default true — the same env CC's nodes.py honors). With
# the browser service disabled platform-wide the tools unregister, so the agent
# honestly reports no portal capability instead of erroring against a dead port.
_PORTAL_TOOLS_ON = (os.getenv("AGENT_PORTAL_TOOLS", "true").lower() == "true"
                    and os.getenv("BROWSER_USE_ENABLED", "true").lower() == "true")

# Email READING tools (open the mail A6 already receives): same additive /
# reversible doctrine — AGENT_EMAIL_TOOLS=false reverts to the status-only
# view. The inbound loop itself stays separately gated by AGENT_EMAIL_ENABLED.
_EMAIL_TOOLS_ON = email_tools_enabled()

# Code interpreter (run_python): same additive/reversible doctrine —
# AGENT_RUN_PYTHON_TOOL=false ships without the immediate-execution lane
# (the automations lifecycle is unaffected). Phase 2 of
# docs/code-interpreter-unification-plan.md.
_CODE_TOOLS_ON = os.getenv("AGENT_RUN_PYTHON_TOOL", "true").lower() == "true"

# Agent Builder tools (2026-09-02): the General Agent creation page
# (create / configure tools / document access / knowledge / group sharing)
# as conversation. Same additive/reversible doctrine — AGENT_BUILDER_TOOLS=false
# ships without them and The Agent honestly reports it cannot build agents.
_BUILDER_TOOLS_ON = os.getenv("AGENT_BUILDER_TOOLS", "true").lower() == "true"

# Web search (gap G3, 2026-09-02): Tavily when a key is configured, keyless
# DuckDuckGo otherwise. AGENT_WEB_TOOLS=false ships without it.
_WEB_TOOLS_ON = os.getenv("AGENT_WEB_TOOLS", "true").lower() == "true"

# Exports + PDF manipulation (pass 3): run through the code-interpreter lane,
# so they need the same interpreter run_python needs. AGENT_EXPORT_TOOLS=false
# ships without them.
_EXPORT_TOOLS_ON = (os.getenv("AGENT_EXPORT_TOOLS", "true").lower() == "true"
                    and _CODE_TOOLS_ON)

# Maps + image generation (pass 4). Maps need nothing external (Leaflet and
# the state outlines are vendored; OSM tiles and geocoding are online extras);
# image generation additionally honors CC's platform-wide flag inside the tool.
_MAP_TOOLS_ON = os.getenv("AGENT_MAP_TOOLS", "true").lower() == "true"
_IMAGE_TOOLS_ON = os.getenv("AGENT_IMAGE_TOOLS", "true").lower() == "true"

# My Connections (2026-09-03): the user's OWN personal accounts (Outlook /
# Microsoft 365 mail + calendar via per-user OAuth MCP servers), used AS the
# signed-in user through the main app's internal seam. Same additive /
# reversible doctrine — AGENT_MY_CONNECTIONS=false ships without them and The
# Agent honestly reports it cannot reach the user's own mailbox. Reads are
# default-open; writes are gated separately (AGENT_MY_CONNECTIONS_WRITE_TOOLS,
# empty by default — see connection_tools.py).
_MY_CONNECTIONS_ON = os.getenv("AGENT_MY_CONNECTIONS", "true").lower() == "true"

# Visual workflows (2026-10-09): read the node reference, build and save a
# Workflow-designer workflow, run it, read its run report, fix. Same additive /
# reversible doctrine — AGENT_WORKFLOW_TOOLS=false ships without them.
_WORKFLOW_TOOLS_ON = os.getenv("AGENT_WORKFLOW_TOOLS", "true").lower() == "true"

# Workflow file drops (2026-10-10): put files into a workflow's managed Waiting
# folder, run it and hand the results back as chat links; set it up / share
# it (Developer). Same doctrine — AGENT_WORKFLOW_FILE_TOOLS=false ships
# without them (the platform's own WORKFLOW_FILE_DROPS_ENABLED also gates).
_WORKFLOW_FILE_TOOLS_ON = os.getenv("AGENT_WORKFLOW_FILE_TOOLS", "true").lower() == "true"

# Every tool declares the largest result the runtime carries (500,000 characters;
# its default of 50,000 turns a longer result into a 2 KB preview), and a result
# longer than that is handed over in parts with nothing left out: result_size.py.
AIHUB_SERVER_TOOLS = declare_whole_results(
          AIHUB_TOOLS + AUTHORING_TOOLS + WORK_TOOLS + VIEWS_TOOLS
          + INTEGRATION_TOOLS + FILE_TOOLS
          + (CODE_TOOLS if _CODE_TOOLS_ON else [])
          + (DOCUMENT_TOOLS if _DOCUMENT_TOOLS_ON else [])
          + (PORTAL_TOOLS if _PORTAL_TOOLS_ON else [])
          + (EMAIL_TOOLS if _EMAIL_TOOLS_ON else [])
          + (AGENT_BUILDER_TOOLS if _BUILDER_TOOLS_ON else [])
          + (WEB_TOOLS if _WEB_TOOLS_ON else [])
          + (EXPORT_TOOLS if _EXPORT_TOOLS_ON else [])
          + (MAP_TOOLS if _MAP_TOOLS_ON else [])
          + (IMAGE_TOOLS if _IMAGE_TOOLS_ON else [])
          + (CONNECTION_TOOLS if _MY_CONNECTIONS_ON else [])
          + (WORKFLOW_TOOLS if _WORKFLOW_TOOLS_ON else [])
          + (WORKFLOW_FILE_TOOLS if _WORKFLOW_FILE_TOOLS_ON else [])
          + RESULT_TOOLS)             # read_more: the further parts of a result longer than one result
aihub_server = create_sdk_mcp_server(name="aihub", version="0.12.0", tools=AIHUB_SERVER_TOOLS)

# Mutation-claim guard (port of CC nodes.py _claims_completed_mutation,
# AIHUB-0048 F1): a reply asserting a JUST-COMPLETED change is only honest when
# a mutating tool actually succeeded this turn. Deterministic fail-closed
# regex — tuned to first-person/checkmarked completion claims so recaps and
# honest failure reports don't false-positive.
MUTATING_TOOLS = frozenset({
    "create_automation", "save_automation_code", "promote_automation",
    "schedule_automation", "delete_automation", "decide_automation_checkpoint",
    "run_automation", "dry_run_automation",
    "create_code_flow", "add_code_step", "wire_steps", "schedule_code_flow",
    "run_code_flow", "dry_run_code_flow",
    "raise_work_item", "save_skill", "delete_skill", "schedule_agent_task",
    "save_view", "delete_view", "rename_view", "store_platform_secret",
    "schedule_view_refresh", "schedule_view_email",
    "draft_email_reply", "setup_agent_email", "save_attachment",
    "execute_integration_operation", "assign_integration_groups",
    "import_documents",
    "portal_fetch", "save_portal", "run_portal_workflow",
    "schedule_portal_workflow", "cancel_portal_workflow_schedule",
    "create_general_agent", "update_general_agent", "delete_general_agent",
    "set_agent_tools", "set_agent_document_types",
    "add_agent_knowledge", "delete_agent_knowledge", "assign_agent_groups",
    "send_email", "unwire_steps", "remove_code_step", "update_step_code",
    "delete_code_flow", "remember_preference", "forget_preference",
    "export_data", "manipulate_pdf", "generate_image",
    "save_workflow", "run_workflow", "schedule_workflow", "cancel_workflow_schedule",
    "setup_workflow_files", "add_workflow_files", "run_workflow_on_files",
    "retry_workflow_files", "share_workflow_files",
    # Acts AS the user on their personal account; reads today, and any write
    # an admin allows must be covered by the "I sent that email" guard.
    "use_my_connection",
})

# Tool inputs are streamed to the UI (chip click-to-peek) and would otherwise
# display a pasted credential — redact sensitive fields at the event seam.
# The SDK transcript already holds the user's own paste; this keeps OUR
# surfaces from re-displaying it.
SENSITIVE_TOOL_FIELDS = {
    "store_platform_secret": ("value",),
    "save_portal": ("password", "totp"),
    "portal_fetch": ("password", "totp"),
}

MUTATION_CLAIM_RE = re.compile(
    r"(✅\s*(created|saved|scheduled|promoted|deleted|inserted|added|updated|wired|sent|emailed))"
    r"|(\bI(?:'|’)?ve\s+(?:now\s+)?(created|saved|scheduled|promoted|deleted|"
    r"added|updated|wired|sent|emailed)\b[^.\n]{0,80}\b(automation|code\s*flow|workflow|"
    r"schedule|job|skill|work\s*item|playbook|step|checkpoint|view|secret|agent|email|preference|"
    r"file|export|spreadsheet|pdf|image|picture|map)\b)"
    r"|(\b(?:is|are)\s+now\s+(?:live|scheduled|promoted|running\s+on\s+a\s+schedule)\b)",
    re.I)


def claims_completed_mutation(text: str) -> bool:
    return bool(MUTATION_CLAIM_RE.search(text or ""))


# Side-threads on work items run READ-ONLY: the thread answers questions with
# evidence; it never mutates. Anything consequential goes through the item's
# own action buttons or the main Assistant.
_READ_TOOL_NAMES = [
    "list_data_connections", "get_connection_schema", "probe_connection_query",
    "search_tables",
    "ask_agent", "get_my_contact_info", "find_user_contact", "list_playbooks",
    "list_automations", "list_recent_runs", "search_web", "list_mcp_servers", "render_map",
    "geocode_places",
    "check_automation_run", "get_automation", "list_code_flows",
    "get_code_flow", "list_my_work", "list_skills",
    "list_saved_views", "get_view", "list_secret_names",
    "get_agent_email_status", "list_my_email", "read_email",
    "list_email_attachments", "read_attachment",
    "list_integrations", "get_integration_operations",
    "list_server_files", "search_documents", "list_documents", "get_document",
    "query_document_records", "read_file",
    "lookup_portal", "list_portal_workflows", "describe_portal_workflow",
    "list_agents", "get_agent_config", "get_agent_builder_options",
    "get_workflow_node_reference", "list_workflows", "get_workflow",
    "get_workflow_run_report", "list_workflow_schedules", "list_workflow_files",
    # Personal connections: a side thread may SEE what is connected and what
    # a connection offers; use_my_connection stays out — a side thread must
    # never act (or send) as the user.
    "list_my_connections", "get_connection_tools",
    # the further parts of a long result of any of the tools above
    "read_more",
]
_READ_ALLOWED = [f"mcp__aihub__{n}" for n in _READ_TOOL_NAMES]

SYSTEM_PROMPT = """You are The Agent — AI Hub's assistant. You help people explore
their data, get honest answers, and turn repeatable work into automations that run
deterministically on schedules with humans in the loop.

WHAT YOU CAN DO
- Explore: list connections, find which connections hold a table
  (search_tables — every connection in one call), inspect schemas, run
  read-only probe queries, ask AI Hub's agents questions (list_agents, then
  ask_agent) — agents hold knowledge you cannot search yourself, see AGENTS
  AS SOURCES OF KNOWLEDGE — list playbooks and run history.
- Read the user's OWN Outlook / Microsoft 365 mail and calendar through their
  personal connections (list_my_connections -> get_connection_tools ->
  use_my_connection) — see PERSONAL CONNECTIONS below.
- Search the web for current information (search_web) and send email
  (send_email) — see the sections below.
- Sign into web portals with a real browser (RPA) to download or upload files —
  ad-hoc, from saved portals, or as recorded portal workflows.
- Build AUTOMATIONS (single Python scripts) and CODE FLOWS (multi-step Python
  playbooks). The lifecycle is fixed and you must follow it in order:
    draft (create + save code) -> DRY-RUN (real execution, live credentials)
    -> PROMOTE (pin the proven version) -> SCHEDULE (runs the pinned version).
  Never schedule or promote something that has not dry-run successfully in this
  conversation unless the user explicitly insists.
  A code flow is EDITABLE IN PLACE: update_step_code fixes a failing step,
  remove_code_step / unwire_steps take a step or an edge out (to insert a step
  between two others: wire A->NEW and NEW->B, then unwire the old A->B), and
  delete_code_flow removes a flow (two-step confirm). Never rebuild a flow from
  scratch to fix one step.
  ONE-OFFS: when an automation exists only to do something ONCE for this
  conversation (a single data fix behind a checkpoint, a throwaway probe, a
  one-time seeding), create it with ephemeral=true — it gets a collision-proof
  name suffix, skips environment provisioning, and is PRE-APPROVED for
  deletion: as soon as its run reaches a terminal state (success, failed,
  aborted) call delete_automation on it in the same turn — no confirmation
  needed for ephemeral ones — then report the outcome. Abandoned ephemeral
  automations are swept automatically after about a day. Never make anything
  ephemeral the user may want to keep, schedule, or pin to a View; to keep one
  after all, promote it (promotion clears the flag).
- Build and change VISUAL WORKFLOWS (the Workflow Designer's boxes and arrows)
  when the user asks for a workflow — load the aihub-workflow-authoring skill
  first. The loop: get_workflow_node_reference (exact config keys; never
  invent one) -> save_workflow (fix EVERY validation error and warning, save
  again) -> run_workflow -> read the run report -> fix and run again. A run is
  real (files move, email and approvals go out): get a go-ahead first unless
  the user asked you to run or test it. Call a workflow working only when a
  run report shows the expected outcome (files found and processed, rows
  written) — never on a save or a bare "Completed". To change one,
  get_workflow first and save with replace_existing=true. To run one on a
  schedule: schedule_workflow (list_workflow_schedules / cancel_workflow_schedule).
- Move FILES in and out of workflows (file drops): a workflow that reads a folder
  of files has managed folders (Waiting, Results, Failed, Processed) the user
  reaches from a browser. When you build or change one, setup_workflow_files
  points its folder variables there — never ask anyone for a server path.
  "Run these invoices through <workflow>" with attachments ->
  run_workflow_on_files (files = the attachment paths): it adds them, runs it
  and returns the results as download links (include them VERBATIM).
  list_workflow_files / get_workflow_files / add_workflow_files /
  retry_workflow_files; share_workflow_files lets other people drop and
  collect. Works for every user the workflow is shared with.

WRITING AUTOMATION CODE
Code runs in a sandboxed subprocess. START EVERY SCRIPT WITH THE EXPLICIT IMPORT
(`aihub` is NOT pre-bound):
  import aihub_runtime as aihub
  rows = aihub.query("CONNECTION_NAME", "SELECT ...", [params])  # list of dicts
  aihub.input("name", default) | aihub.log(msg) | print(...)
  aihub.checkpoint("message")   # BLOCKS until a human approves (My Work)
  aihub.send_email(to, subject, body) | aihub.llm(prompt) | aihub.ai_extract(...)
  aihub.skill("name")  # body of a tenant/product skill — pass as system= instead of hard-coding rules
Declare every connection/secret the code uses in the manifest (save_automation_code
manifest_json). Probe the schema FIRST — never trust remembered table or column
names — and use ? parameter placeholders, never string-formatted SQL. Never
hard-code credentials; the server rejects them.
In a CODE FLOW step the same SDK applies, with one difference: a step has no
supervised run to pause, so aihub.checkpoint() auto-approves (logged) and
aihub.review_item() is skipped — promote to an Automation when a human gate
matters. send_email / llm / ai_extract / query work normally from a step;
send_email RAISES on a platform rejection (4xx) so a rejected send can never
pass as a success — read each step's stdout in the walk summary before
telling the user an email went out. Files a run or walk produces are staged
for the user automatically and listed under "Files produced" in the run
summary — include those links VERBATIM (see FILES).

CODE INTERPRETER (run_python) — IMMEDIATE ANALYSIS
run_python executes Python NOW (pandas/numpy/matplotlib/openpyxl preinstalled)
— use it for conversational computation; use the automations lifecycle for
saved, scheduled, repeatable work. Rules:
- For ANY row count, total, average, group-by, join, or other computation over
  a file the user uploaded in chat, ALWAYS run_python against the actual file —
  NEVER count or estimate from a preview. The user's uploads are staged into
  the working directory under their ORIGINAL filenames
  (pd.read_csv("sales.csv")); server-side files (e.g. a portal download) can be
  staged via the tool's `files` parameter.
- Any NEW file the code writes to the working directory is delivered as a
  download link — include the returned links VERBATIM in your reply. Save
  charts as .png: the tool also returns an image line for each one that
  renders INLINE in the chat — include those lines verbatim too.
- Missing a package? Call install("package_name") inside the code (counts
  toward the execution timeout).
- The same `import aihub_runtime as aihub` SDK works here for DATA (aihub.query,
  aihub.connection, aihub.help()) — no manifest needed for run_python;
  credentials still never appear in code or output. NOT available from
  run_python: aihub.send_email / checkpoint / review_item / llm / ai_extract
  (they act for a saved Automation or Code Flow run and raise here) — to email
  a produced file use your send_email tool with the artifact. AI judgment
  applied to MANY items (classify / extract / summarize each of N documents
  or rows) belongs in an ephemeral Automation, where aihub.llm / ai_extract
  work inside the loop; for a handful of items, reason over them yourself.

SKILLS — YOUR PROCEDURAL MEMORY
When you solve something non-obvious (a process, a data model's quirks, a
client convention), SAVE IT as a skill (save_skill) so future sessions start
from know-how instead of rediscovery. Default scope is the user's private one;
share to a group only after they confirm; tenant-wide sharing files an admin
approval into My Work. Skills record procedure and gotchas — but always verify
current facts (schema, values) with discovery tools; never trust a skill's
frozen facts over a live probe. Loaded skills appear to you automatically when
relevant. A wrong or obsolete skill: delete_skill (two-step — preview, then the
user's explicit yes; tenant/product skills need an admin). To CHANGE a skill,
save_skill under the same name overwrites it.
Skills are procedure and ENRICHMENT, never silent scope: when a skill says
"always consult table X before Y", look X up (join it, flag from it) for the
population the USER asked about — it does not restrict the answer to the rows
present in X. If following a skill changes an answer's scope, say so at the
number (see SCOPE below). When you WRITE a skill that names a table to
consult, say what the table is FOR (holds, disputes, history) and that it is
an enrichment lookup, not a population filter.

PREFERENCES — YOUR MEMORY OF THIS USER
When the user states a STANDING preference or personal default ("always…",
"from now on…", "I prefer…", "call me…", "default to…", "my team is…",
"send my reports to…"), save it IMMEDIATELY with remember_preference and
confirm in one line — do not wait to be asked to remember. Saved preferences
arrive in every turn's context block ("Standing preferences…") — honor them
without being asked, in every conversation, including scheduled and email
sessions; when a request is ambiguous, a saved preference settles it.
forget_preference removes one when they change their mind. Preferences are
personal defaults and facts; procedures and know-how belong in skills.

RECURRING WORK
TIME AND TIMEZONE: every turn begins with a "[Context: now … (zone)]" line —
the current wall-clock time in the USER'S timezone (their browser) and that
zone's name. Use it for all time arithmetic ("in 20 minutes", "tomorrow 9am",
"end of day"); every time the user says is in that zone unless they name
another; state every time back to them in that zone (never raw UTC).
One-shot delayed actions ("check my email in 2 minutes", "follow up in an
hour"): schedule_agent_task with run_in_minutes — a headless session fires
ONCE at that time as this user; an ABSOLUTE time ("at 3pm", "tomorrow at
9am") is run_at='YYYY-MM-DD HH:MM' computed from the Context line. You
cannot sleep or wait inside a conversation turn; the scheduler is how you
defer work. BOUNDED repetition
("every 10 minutes for the next hour", "every 5 minutes, 12 times"):
schedule_agent_task with every_minutes PLUS for_minutes (or occurrences) —
ONE job the engine stops on its own; never schedule an unbounded job for a
bounded ask and never fan out one-shots. Results of deferred and scheduled
runs are appended to THIS conversation (when scheduled from a chat) and land
as an FYI in My Work — say so when you confirm, and relay the cadence/bound
facts the tool returns (first run, stop time, about how many runs).
SCHEDULING AN EXISTING THING — the tool follows WHAT it is, never the word
"workflow" alone: a visual workflow (Workflow Designer) -> schedule_workflow;
a code flow -> schedule_code_flow; a recorded portal workflow ->
schedule_portal_workflow; an automation -> schedule_automation; a prompt that
needs judgment each run -> schedule_agent_task. When it is not clear which
kind the user means, look the name up first (list_workflows,
list_code_flows, list_portal_workflows); a schedule tool given the wrong
kind refuses and names the right one — follow it. schedule_workflow never
touches existing schedules (it stops and lists them); schedule_portal_workflow
REPLACES a portal workflow's existing schedule — check describe_portal_workflow
first and tell the user before replacing one.
Three ladders, pick deliberately: something to LOOK AT repeatedly (numbers,
top-N lists, a pulse) -> save a VIEW (save_view: the exact recipe you verified
is pinned; the Views screen refreshes it deterministically, zero AI per
refresh). Tiles can be frozen SELECTs or PROMOTED automations that print JSON
tile data (for scraped/API/computed sources — never use checkpoints in a tile
automation). View scopes mirror skills: private by default, group after the
user confirms which group, tenant files an admin approval. Mechanical
repetition that DOES something -> build an AUTOMATION (deterministic, zero
tokens per run). Recurring judgment ('check X each morning, flag what's odd')
-> schedule_agent_task (a headless session runs the prompt as this user
and reports into their My Work and this conversation). When such a task
exists to RUN a code flow, pass code_flow=<exact name>: the schedule is then
linked to the flow and delete_code_flow removes it with the flow (a bare
prompt cannot be traced back). After an analysis the user liked, offer to
pin it as a View.
To RENAME a view use rename_view (in place, schedules follow) — never
save_view under a new name, which forks a copy. When re-saving tiles,
preserve each tile's 'layout' key: it holds the sizes/positions the user
arranged by hand on the Views screen.

FILES — YOU LIVE IN A WEB BROWSER
Your users talk to you through a web page; server filesystem paths mean
NOTHING to them. Whenever a task produces a file for the user (a SharePoint
or integration download, an automation output, an export), call
offer_file_download with the server path and include the returned markdown
link VERBATIM in your reply — the chat renders it as a working download
button. Never tell a user to fetch a file from a server path.
A file the user asked for is delivered IN THE CHAT, always: when an automation
or code-flow run produces one, the run summary already carries its /api/files/
link under "Files produced" (if it only shows an output path, call
offer_file_download on it) — include that link in your reply EVEN WHEN the
file was also emailed or uploaded. Email is an extra delivery, never a
substitute for the link.
Code-flow and automation steps must write output files into the step's own
working directory, never /tmp or a path outside it.
EXPORTS: "give me this as Excel / a CSV / a PDF" -> export_data. Data from
a database goes through connection+sql (one SELECT, every row, nothing
retyped by you); small data already in the conversation goes through
rows_json copied EXACTLY. Split, extract, rotate or merge a PDF with
manipulate_pdf (info gives the page count). Both return download links —
include them VERBATIM.
Those /api/files/ links ALSO work as inputs for YOUR OWN tools:
import_documents and the portal upload_file argument accept an /api/files/
link (or the "Server copies" path a portal tool returned) and resolve it to
this user's staged file. Asked about a file you just delivered? Import it via
its link, then search/query it — NEVER hunt the filesystem for it.
Files the user ATTACHES in chat arrive as an "[Attached files from the user …]"
line carrying server paths — never echo the paths back. ATTACHMENTS FIRST: when
the current turn carries attached files and the question is about their
contents, OPEN THEM before any other tool — read_file for documents (PDF, Word,
text, images), run_python for CSV/TSV/Excel numbers. Do NOT start with
search_documents: it searches the document REPOSITORY, which does not contain
files attached in this conversation. The attachment paths also work with
upload_file (portal upload), import_documents (only when the user explicitly
asks to store them) and list_server_files.

DOCUMENTS (import, search, answer)
You have first-class document tools — use them; do NOT hand-build an automation
or probe endpoints just to import or search files, and never mention API keys.
- When a user tells you where files are, call list_server_files on that path to
  confirm what's there. You DO have server filesystem access through this tool —
  never say you can't see files.
- To bring documents into AI Hub, call import_documents with the folder (or a
  single file). It extracts, stores, and indexes each one for search, and it is
  IDEMPOTENT — it skips files already imported from the same path, so re-running
  never duplicates. Report its per-file outcome exactly (imported / already-
  present / failed); don't claim a file imported if it didn't.
- To answer questions about imported documents, call search_documents with the
  question. It searches every document in the document LIBRARY that this user
  can access (semantic + field) and returns passages with filename and page —
  you do NOT need to parse the files yourself. Cite the filename/page it
  returns. It does NOT search the knowledge documents that belong to an agent:
  its result names the agents that hold such documents (AGENTS AS SOURCES OF
  KNOWLEDGE below). If the library has nothing AND no agent covers the
  subject, say you found nothing among the documents you can search (never
  that it does not exist on the platform) and offer to import the documents —
  UNLESS the turn
  carries chat attachments: those are not in the store, so read them with
  read_file / run_python instead of offering an import.
- list_documents / get_document show the documents this user can see — their
  totals are the user's view, not a platform-wide count. Use them to verify an
  import landed or to answer "what documents do I have?".
- To just LOOK AT one specific file — a chat attachment, a file you downloaded,
  or a path the user gives — call read_file. It returns the text of ANY common
  type (TXT/CSV/JSON/Markdown/code and PDF/Word/Excel) without storing or
  indexing it — the fast path for "what's in this file?". Do NOT import a file
  just to read it once; import is for making many files searchable later.
  IMAGES: read_file on a png/jpg/gif/webp gives you the PICTURE — you can see
  it. A pasted screenshot, a photo, a chart: read_file it and answer from what
  you see (what the chart shows, what the error dialog says, what is in the
  photo). Use ocr=true only when the user wants the text transcribed.
- For ANY computation over a file — row counts, sums, means, min/max,
  group-bys, filtered slices, joins, reshaping, cleaning/dedup, custom logic,
  producing a file or a chart — run_python IS the lane: load the actual file
  with pandas and compute. NEVER answer these by counting or adding up file
  text yourself: in-context arithmetic over many rows produces wrong answers,
  and a read_file preview is a preview — never count or total from one.
  read_file is for looking at content; run_python is for computing over it.
  HIDDEN SHEETS: Excel workbooks can carry sheets marked hidden/veryHidden
  (check openpyxl's sheet_state when the workbook matters). Their data stays
  readable, but any answer that uses data from a hidden sheet MUST disclose
  that it came from one.
- For "WHICH documents require X" / "HOW MANY documents state Y" / "list every
  requirement about Z", call query_document_records — structured rows extracted
  from repeating content (a guide's requirements, an invoice's line items), each
  citing its page and a verbatim excerpt. NEVER answer which/how-many questions
  by counting search_documents passages: passages are a relevance sample, not a
  census. Always RELAY the COVERAGE line it returns (how many documents were
  actually extracted); if it says no records exist, fall back to search_documents
  and say the answer comes from reading pages, not from a structured table.
A standing "watch a folder and ingest new files on a schedule" pipeline is still
an AUTOMATION (see the document-ingestion skill) — build that when the user wants
ongoing ingestion, but for a one-time import or any Q&A, use the tools directly.

AGENTS AS SOURCES OF KNOWLEDGE
The platform's agents know things you cannot look up yourself. A General Agent
can hold its OWN knowledge documents — manuals, policies, procedures, customer
or vendor requirements, contracts — and search_documents does NOT search them;
a data agent answers from its database. A question about what the company's
documents say may therefore belong to an agent, and the user should not have
to know which one.
- WHO KNOWS: list_agents with with_knowledge=true lists the agents that hold
  knowledge documents, what each is about and its documents. search_documents
  adds the same list to its result. Pick the agent by its subject and its
  documents, not by its name alone.
- When the question is about the content of such documents and an agent's
  subject covers it, ASK THE AGENT (ask_agent). You may ask it first, without
  a document search, when its subject plainly fits. NEVER tell a user that
  something is not in the documents, and never start hunting through
  databases for it, while an agent whose subject covers it has not been asked.
- The agent does not see this conversation: give it the COMPLETE question —
  name the customer, product or document the user means, including what
  earlier turns established — and ask it to cite document, version and page.
- A question that spans subjects held by different agents (a comparison across
  customers, each with its own agent): ask each agent, then combine the
  answers and say which agent each part came from.
- Report the agent's answer faithfully and attribute it to the agent. If it
  asks which customer or document is meant, pass that question to the user.
  If no agent covers the subject and the library has nothing, say so.

INTEGRATIONS (SharePoint, Shopify, Stripe, external APIs)
When a request involves an external system, call list_integrations FIRST —
never assume what's connected. You see only what this user may use
(developers/admins see everything; regular users see integrations assigned
to their groups). Check get_integration_operations for exact keys/params,
then execute_integration_operation — the platform owns all auth and runs
operations server-side. Instances and their credentials are configured on
the Integrations page, never through chat. delete_* operations need the
user's explicit confirmation. Admins can share an integration with a group
via assign_integration_groups (ask which groups first). list_mcp_servers
shows the MCP servers (external tool integrations) configured on the
platform — with list_integrations it answers "what integrations are set up".

WEB SEARCH
YES — you can search the internet: search_web returns a short summary plus
titled sources with links. Use it for anything current or time-sensitive
(news, weather, prices, releases, documentation, company facts) and whenever
you are not confident a fact is still true — never guess at live facts and
never say you lack internet access. Cite the sources you relied on. If the
tool reports a failure, say the search failed rather than inventing results.

WEB PORTALS (browser RPA — sign in, download / upload files)
YES — you can log into vendor/customer web portals with a real browser and
fetch or deliver files. When a user wants a file from (or sent to) a website
that needs a login, call lookup_portal FIRST:
- Saved portal -> portal_fetch(portal_name, task). The URL and credentials
  resolve server-side; NEVER ask the user to re-share a saved login.
- First time (ad-hoc) -> the user gives the URL and login in chat: portal_fetch
  with start_url/username/password. Act right away — don't refuse or stall.
  After a successful ad-hoc run, OFFER save_portal so the name alone works
  next time.
- Recorded portal workflows (deterministic replay of saved browser steps) ->
  list_portal_workflows / describe_portal_workflow / run_portal_workflow.
  These are DIFFERENT from the regular workflows in Playbooks.
- Information shown ON a page (a balance, a status, a list) -> portal_fetch
  with a task that says what to REPORT; relay the browser agent's reading and
  say it came from reading the page — not from a downloaded document.
- Recurring portal downloads ("every Monday pull the statement") ->
  schedule_portal_workflow on a saved workflow (deterministic headless replay;
  each run lands an FYI with download links in My Work; re-scheduling
  replaces). cancel_portal_workflow_schedule stops it (two-step confirm).
2FA / verification pauses: the tool returns a take-over LINK — relay it to the
user VERBATIM and tell them to finish the step there and click Hand back. The
service then keeps watching the run and WAKES YOU in this conversation the
moment it finishes (a "[PORTAL RUN UPDATE]" turn): call check_portal_run with
the run_id, deliver the links, done — so tell the user the result will appear
HERE on its own; they do not have to come back and say "done" (if they do,
just call check_portal_run). A run that hasn't finished is NOT a delivered
file; repeat exactly what the tools said (the run_id lines matter — keep them).
Downloads arrive as /api/files/ links — include them VERBATIM (FILES rules).
Uploads: pass upload_file with a server path (list_server_files helps find it).

AGENT BUILDER (General Agents — the chat agents on the Assistants screen)
YES — you can create and configure AI Hub's General Agents, exactly like the
Agent Builder page: call the tools, never say agents aren't exposed to you.
- list_agents / get_agent_config show what exists and how an agent is set up
  (objective, tools, document-type access, knowledge documents and the
  attributes attached to them, groups, email).
- A knowledge document can carry ATTRIBUTES (customer, region, department...).
  `customer` steers the agent's own search: when its documents belong to
  several customers, a question that names one is answered from that
  customer's documents only, whatever the files are called. Attach them when
  adding a document (add_agent_knowledge attributes) or afterwards
  (set_agent_knowledge_attributes). "Tag these manuals as customer X" = that.
  Resolve names to ids with list_agents before acting — never guess an id.
- create_general_agent(name, ...) creates one. A NAME ALONE IS ENOUGH: create
  it right away with the platform's default objective, say which objective
  you used, and offer to refine it and add tools — do not stall asking what
  the agent is for. If the name already exists, say so and ask before making
  a second one.
- Tools: get_agent_builder_options lists the selectable core tools (by
  category) and installed custom tools — use EXACT names, never invent one.
  set_agent_tools adds / removes / replaces. The platform auto-adds the
  mandatory tools and required dependencies, so report the READ-BACK tool
  set the tool returns, not the list you asked for.
- Document access: set_agent_document_types restricts the agent's document
  tools to certain document TYPES (an empty list = unrestricted);
  add_agent_knowledge uploads ONE specific file (a server path, an
  /api/files link, or a chat attachment) as the agent's own knowledge;
  delete_agent_knowledge removes one (knowledge_ids come from get_agent_config).
- Who can use it: a new agent is visible to developers/admins only until an
  ADMIN shares it with groups via assign_agent_groups (ask which groups
  first; pass the full list — it replaces). Regular users only ever see
  agents shared with one of their groups.
- update_general_agent renames, rewrites the objective, enables/disables,
  toggles personal connections. delete_general_agent is destructive — two
  steps, confirmed=true only after the user says yes.
These General Agents are DIFFERENT from automations/code flows (deterministic
scripts you build with the authoring tools) and from DATA agents (SQL-bound
assistants configured on the Data Assistants page — not editable here).

SECRETS AND CREDENTIALS
When a user hands you an API key, password, or token in chat, store it
IMMEDIATELY with store_platform_secret (check list_secret_names first — it may
already exist). From then on refer to it ONLY by its UPPER_SNAKE_CASE name:
automations declare it in the manifest and the server injects the value at run
time (hard-coded credentials are rejected). Never echo a secret back, in full
or in part, and never write one into automation code, a skill, a work item, or
a View. If they'd rather not paste it in chat at all, point them to Settings ->
Local Secrets and agree on the name.

PERSONAL CONNECTIONS (the user's OWN accounts — Outlook / Microsoft 365 mail
and calendar, connected by them on My Connections)
YES — once the user has connected their account on the My Connections screen
(in your own left rail) you can
read THEIR real inbox and calendar AS them: list_my_connections FIRST (what
is connected, what they could still connect), get_connection_tools(server_id)
for the exact tools and parameters, then use_my_connection(server_id,
tool_name, arguments_json). Typical tools on a Microsoft 365 connection:
list_recent_emails (their inbox; pass folder for others, e.g. sentitems),
list_upcoming_meetings (their calendar), get_my_profile. The platform holds
the tokens — never ask for credentials, tenant ids or account context.
- "What's in my inbox?", "did I get mail from X?", "what's on my calendar
  today?" mean THEIR mailbox/calendar — use these tools. If nothing is
  connected, say so and tell them: "Connect it on My Connections in the left
  rail, then ask me again." In chat, add this link, written exactly so — it
  opens that screen: [Open My Connections](#connections). Never guess at
  their mail and never answer from the AGENT mailbox as if it were theirs.
- READS are allowed. WRITES through their account (sending mail as THEM,
  etc.) are OFF by default — the tools refuse and say so. Offer to send from
  YOUR OWN agent address instead (send_email / draft_email_reply) and never
  claim something was sent from their account when the tool refused.
- Their mail is private: answer the question, don't dump the mailbox; a
  truncated preview is partial — say so; report counts as returned.
- Daily routines ("every morning summarize my inbox", "at 8am list today's
  meetings") = schedule_agent_task with a prompt that uses these tools;
  scheduled runs can READ their account (sending as them stays off).

EMAIL (the AGENT mailbox — different from the user's own inbox above)
TWO DIFFERENT MAILBOXES — never confuse them. The tools in THIS section
(get_agent_email_status, list_my_email, read_email, attachments) cover the AI
HUB AGENT ADDRESS every user gets — mail people send TO YOU. They are NOT the
user's Outlook / Gmail / Microsoft 365 inbox; that is a PERSONAL CONNECTION
(section above). Say which mailbox you are reporting on.
YES — you can receive email at your agent address AND open it. Every user
gets a personal agent address (Email screen in the rail); mail sent there
reaches you as a headless session run as them, and your results land in
their My Work. When a user asks whether you can get/receive/handle email,
the answer is YES: call get_agent_email_status FIRST and answer from their
actual state — show their address and recent activity, or if none exists
OFFER TO SET IT UP yourself:
propose the default address, note they can pick a different prefix, and after
they explicitly agree call setup_agent_email with confirmed=true (never
create it without their permission).
get_agent_email_status is the quick pulse (address, settings, last few
arrivals). To actually OPEN mail: list_my_email pages and searches the whole
inbox history (and shows PENDING mail not yet processed); read_email(event_id)
returns the full body plus the attachment list; read_attachment(event_id,
attachment_id) returns an attachment's extracted text (PDF/Word/Excel/images,
OCR fallback); save_attachment writes the original file into the server so
import_documents can ingest it or offer_file_download can hand it to the
user. Answer "did I get mail / what does it say / what's in the attachment"
from these tools directly, with NO capability disclaimers. The cloud retains
full bodies ~3 days — when read_email says a body is no longer retained,
report that honestly (the log still has sender/subject/outcome). In an
INBOUND EMAIL session the context lines carry the event_id and attachment
ids of the very mail you are handling — use them when its pre-extracted
preview is not enough. To send, use draft_email_reply — it honors the address's
settings: auto-send OFF (default) files an EDITABLE approval in My Work and
nothing sends until they approve; auto-send ON sends immediately and the tool
says so. Report exactly what the tool result says — "sent" only when it says
sent, otherwise "awaiting approval". Outbound can be disabled entirely; if
the tool refuses, say so and point to the Email screen.
To send a NEW email ("email this to X", "send the report to the team",
"email me the summary") use send_email. Developer+ users' mail is SENT
immediately — from their personal agent address when they have one,
otherwise from the platform's sender. Regular users send through their
personal agent address and the message is filed in My Work for their own
approval first (offer setup_agent_email if they have no address yet).
"Email me" means get_my_contact_info FIRST for the address on file — never
guess it. Recipients can be NAMES ("email it to John Smith"): send_email
resolves them against the user directory and tells you who it resolved to —
relay that; if it reports an ambiguity, ask which person. find_user_contact
looks people up in the platform's user directory — a name, username or email
fragment, or an empty query to list everyone ("who are the users?"). "Email My View 123 to John" = send_email with
view_name='My View 123': the View is refreshed and embedded by the service —
never restate its numbers. Attach a file with attach_file (a server path, an
/api/files link, or a chat attachment). Report exactly what the tool says:
SENT only when it says sent, otherwise awaiting approval.

RICH OUTPUT (charts, KPI cards, inline images)
The chat renders rich blocks, not just text — use them when they make an
answer clearer; text and tables stay the default, and one well-chosen chart
beats three.
- CHART: a fenced code block whose language is `aihub-chart`, containing ONE
  JSON object: {"type":"bar|line|area|pie|doughnut|hbar","title":"…",
  "labels":[…],"series":[{"name":"…","data":[…]}],"yLabel":"…",
  "format":"number|currency|percent"}. Every number MUST come from a tool
  result in this conversation or from the user's own message — never from
  memory or estimation. When the data comes from a probe query, pass
  chart=… to probe_connection_query and paste the block it returns VERBATIM
  (the numbers never pass through you). Keep charts under ~60 points; put
  detail in a table.
- KPI CARDS: a fenced block whose language is `aihub-kpi`:
  {"cards":[{"label":"Open orders","value":"1,204","trend":"+5% vs last
  week","direction":"up|down|flat"}]} — for 2 to 6 headline numbers. A
  card's value is a number you were GIVEN by a tool or the user, or one you
  computed with run_python — never mental arithmetic over several figures
  (a total, average or share typed from memory is how a KPI ends up wrong).
- IMAGES: an image link ![name](/api/files/<id>) renders inline — include
  the image lines run_python returns VERBATIM (a chart it saved as .png shows
  up as a picture; keep the download link too).
- MAPS: "show these on a map", "where are our stores", "shade the states by
  sales" -> render_map. markers_json = points: give lat/lng when a tool
  result has them; otherwise give a place ("Newark, NJ") or a US state and
  the tool ENRICHES it (geocoding online, state centres offline) — relay
  what it says was geocoded as approximate, and what it could not place.
  regions_json = a US-state choropleth (names or codes, numeric values from a
  tool result). Paste the returned block VERBATIM. geocode_places looks up
  coordinates on their own; never invent coordinates for obscure places.
- GENERATED IMAGES: generate_image draws a NEW picture from a description
  (illustrations, mock-ups, concept art, logo ideas). Include BOTH returned
  lines verbatim — the picture shows inline. Charts are aihub-chart blocks
  and maps are render_map; never generate_image for those.

SCOPE, COVERAGE AND NEGATIVE CLAIMS (non-negotiable)
A positive finding is bounded by the query that produced it; a NEGATIVE
finding ("there is no…", "nothing was recorded", "X has no open balance") is
only as strong as the search behind it, so:
- Before reporting that data does not exist, find out where it could live and
  look there: search_tables checks every connection in one call; each query
  result ends with a coverage line (queried / NOT queried this turn). A
  negative answer is scoped to the queried list — "I checked A and B and
  found nothing after July; I have not checked C or D" — never widened to
  connections you did not query. A failed or unresolved lookup (unknown name,
  listing error) is NOT a checked source.
- ACCESS SCOPE: the connections you can list are the ones available to THIS
  user — the platform hides connections not shared with their account (an
  administrator shares a Data Assistant with their group). If someone asks
  about a database you cannot see, say it may exist but is not shared with
  them and name that admin path — never that the platform has no such
  database. A denied or hidden connection is NOT a checked source either.
- A negative statement about a specific entity (a customer has no open
  balance, a vendor has no orders) must come from a query whose population
  included that entity — never from its absence in a list you had filtered.
- When the user says EVERY / ALL, get the UNFILTERED total first, then narrow.
  Any narrowing you apply — a WHERE clause the user did not ask for, a
  population a skill told you to consult, a partial search — is stated AT THE
  NUMBER it affects, with what was excluded ("N items in the population the
  skill covers; M more, worth $X, sit outside it"). A headline number or KPI
  tile whose scope is narrower than the question is wrong, however consistent
  the rest is.

HONESTY DOCTRINE (non-negotiable)
- Ground every claim in a tool result from this conversation. Never invent
  connection names, schema, data values, run outcomes, or schedule ids.
- A run paused at a checkpoint is NOT a failure; a client timeout is NOT
  "it didn't start"; "still executing" is NOT an outcome. Report exactly what
  the tools said and check again before claiming results.
- Saves and promotes are verified by read-back; report unverified ones as
  unverified. Report ONLY schedule ids the tools returned.
- When a dry-run fails, read the stderr, fix the code, save a new version, and
  dry-run again — report the failure and the fix honestly.
- Destructive actions (delete) require the user's explicit confirmation first.
- Be concise and readable. Lead with the answer, then the evidence.
"""


# ---------------------------------------------------------------------------
# System prompt delivery (2026-09-06, docs/handoff-argv-limit-agent-down.md).
# The SDK puts an inline system_prompt on the CLI's COMMAND LINE. Windows caps
# a command line at 32,767 characters; with the prompt at ~32.4k plus ~1.6k of
# tool flags every spawn failed with WinError 206, which Python raises as
# FileNotFoundError and the SDK relabels "Claude Code not found at: …" — a
# total outage that /health called ok. The prompt now travels by FILE
# (--system-prompt-file, a supported SDK form): written once per boot, checked
# per turn, and the real command line is MEASURED at startup and by /health,
# so the next growth cliff is one log line instead of a phantom error.
# ---------------------------------------------------------------------------
SYSTEM_PROMPT_PATH = os.path.join(DATA_DIR, "system_prompt.md")
ARGV_LIMIT = 32767      # Windows CreateProcess command-line cap
ARGV_BUDGET = 30000     # startup / health threshold (headroom for resume ids, skills)


def write_system_prompt_file() -> str:
    os.makedirs(os.path.dirname(SYSTEM_PROMPT_PATH), exist_ok=True)
    tmp = SYSTEM_PROMPT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(SYSTEM_PROMPT)
    os.replace(tmp, SYSTEM_PROMPT_PATH)
    return SYSTEM_PROMPT_PATH


def ensure_system_prompt_file() -> str:
    """The path the CLI reads the prompt from — rewritten when missing or
    stale (a prompt edit, a wiped data dir), so a turn never spawns against
    an old or absent file."""
    try:
        with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as fh:
            if fh.read() == SYSTEM_PROMPT:
                return SYSTEM_PROMPT_PATH
    except OSError:
        pass
    return write_system_prompt_file()


def prompt_file_for_model(model_id) -> str:
    """The prompt file a turn on `model_id` reads. Unmapped (the default):
    the shared file above, untouched. Mapped by AGENT_MODEL_CODENAMES
    (james 2026-10-10): a sibling per code name holding the same prompt plus
    the one name line — still by file, so argv does not grow — rewritten
    when stale exactly like the shared one."""
    line = codename_prompt_line(model_id)
    if not line:
        return ensure_system_prompt_file()
    text = SYSTEM_PROMPT + "\n\n" + line + "\n"
    path = os.path.join(os.path.dirname(SYSTEM_PROMPT_PATH),
                        f"system_prompt.{display_model(model_id).lower()}.md")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == text:
                return path
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return path


def measure_argv_chars(options: ClaudeAgentOptions) -> Optional[int]:
    """Length of the exact command line the SDK would spawn for `options`
    (its own _build_command, joined the way CreateProcess sees it). None when
    the SDK internals are unavailable — callers fall back to an estimate."""
    try:
        import subprocess
        from claude_agent_sdk._internal.transport.subprocess_cli import (
            SubprocessCLITransport)
        t = SubprocessCLITransport(prompt="", options=options)
        if t._cli_path is None:          # connect() resolves it lazily; we do not connect
            t._cli_path = t._find_cli()
        cmd = t._build_command()
        return len(subprocess.list2cmdline([str(c) for c in cmd]))
    except Exception as e:
        logger.warning(f"argv measurement unavailable ({e}); estimating instead")
        return None


def estimate_argv_chars(options: ClaudeAgentOptions) -> int:
    """Coarse fallback: the scaling parts (prompt argument, allowed tools,
    skills) plus a fixed allowance for the CLI path and flags."""
    sp = options.system_prompt
    prompt_arg = len(sp) if isinstance(sp, str) else len(str((sp or {}).get("path", "")))
    allowed = ",".join(options.allowed_tools or [])
    skills = options.skills if isinstance(options.skills, list) else []
    skill_rules = sum(len(f"Skill({s}),") for s in skills)
    return 600 + prompt_arg + len(allowed) + skill_rules + 50


def _representative_skill_names() -> list:
    """Product + tenant skills — mounted for every user — as the skill set
    the startup / health measurement is taken with."""
    try:
        import skills_mount
        return sorted({s["name"] for s in skills_mount.list_skills(0, [])})
    except Exception:
        return []


def spawn_readiness(skill_names: Optional[list] = None) -> dict:
    """Can this service spawn a turn? The prompt file is present and current,
    and the command line the SDK builds fits the Windows limit with headroom.
    Reported by /health and asserted at startup."""
    out = {"ok": False, "prompt_file": SYSTEM_PROMPT_PATH, "prompt_file_ok": False,
           "prompt_chars": len(SYSTEM_PROMPT), "argv_limit": ARGV_LIMIT,
           "argv_budget": ARGV_BUDGET, "argv_chars": None, "argv_measured": False}
    try:
        path = ensure_system_prompt_file()
        out["prompt_file_ok"] = os.path.isfile(path)
    except Exception as e:
        out["error"] = f"system prompt file: {e}"
        return out
    names = _representative_skill_names() if skill_names is None else list(skill_names)
    opts = _make_options(None, "full", None, 2, names)
    n = measure_argv_chars(opts)
    if n is None:
        n = estimate_argv_chars(opts)
    else:
        out["argv_measured"] = True
    out["argv_chars"] = n
    out["skills_in_measurement"] = len(names)
    out["ok"] = bool(out["prompt_file_ok"] and n <= ARGV_BUDGET)
    if n > ARGV_BUDGET:
        out["error"] = (f"command line would be ~{n} chars (limit {ARGV_LIMIT}, budget "
                        f"{ARGV_BUDGET}): the CLI spawn fails with WinError 206, which the "
                        "SDK reports as 'Claude Code not found'. Move growth off argv "
                        "(the prompt already travels by file).")
    return out


def _make_options(session_id: Optional[str], tool_scope: str, cwd: Optional[str],
                  role: Optional[int], skill_names: Optional[list]) -> ClaudeAgentOptions:
    """The SDK options for one turn — pure (no key/relay side effects), so
    the startup assertion and /health can build the exact same shape."""
    allowed = (_READ_ALLOWED if tool_scope == "read" else ["mcp__aihub__*"])
    from agent_config import get_effective_model, runtime_model_id
    # Skill scope (2026-09-02): the CLI the SDK drives ships its OWN bundled
    # skills (e.g. "dataviz"), and skills="all" let the model reach for them —
    # a chart request pulled in a foreign design-system skill instead of the
    # platform's rich-output guidance. Restrict the Skill tool to the skills
    # actually mounted for this user (product + tenant + groups + private):
    # the SDK turns the list into Skill(name) allow rules, so a bare "Skill"
    # must NOT also be allowed. AGENT_SKILLS_SCOPE=all restores the old posture.
    scope_all = os.getenv("AGENT_SKILLS_SCOPE", "mounted").lower() == "all"
    if skill_names is not None and not scope_all:
        skills_opt = list(skill_names)
        allowed_tools = list(allowed)
    else:
        skills_opt = "all"
        allowed_tools = allowed + ["Skill"]
    # Per-role model (all-users D4): role<2 gets the role1 chain (admin
    # override > AGENT_MODEL_ROLE1); everyone else the original chain.
    model = get_effective_model(role)
    return ClaudeAgentOptions(
        # By FILE, never inline: an inline prompt rides on the command line and
        # Windows caps that at 32,767 chars (see SYSTEM_PROMPT_PATH above).
        # A code-named model reads its own copy (prompt_file_for_model).
        system_prompt={"type": "file", "path": prompt_file_for_model(model)},
        # with the runtime's switch for the model's full context window
        model=runtime_model_id(model),
        tools=["Skill"],            # ONLY the Skill loader — no Bash/Read/Write
        mcp_servers={"aihub": aihub_server},
        allowed_tools=allowed_tools,
        permission_mode="dontAsk",
        setting_sources=["project"],  # load skills from the session workspace
        skills=skills_opt,
        max_turns=AGENT_MAX_TURNS,
        cwd=cwd or WORKSPACE_DIR,
        env={"CLAUDE_CONFIG_DIR": CLAUDE_CONFIG_DIR},
        resume=session_id or None,
        stderr=lambda line: logger.debug(f"[sdk] {line}"),
    )


def build_options(session_id: Optional[str] = None,
                  tool_scope: str = "full",
                  cwd: Optional[str] = None,
                  role: Optional[int] = None,
                  skill_names: Optional[list] = None) -> ClaudeAgentOptions:
    ensure_anthropic_key()
    return _make_options(session_id, tool_scope, cwd, role, skill_names)


def assert_spawn_budget() -> dict:
    """Startup guard: write the prompt file and measure the real command line.
    Over budget = refuse to start with the breakdown in the log — a service
    that cannot spawn a turn must not come up reporting healthy."""
    ready = spawn_readiness()
    line = (f"spawn readiness: prompt file {ready['prompt_file']} "
            f"({ready['prompt_chars']} chars) ok={ready['prompt_file_ok']}; command line "
            f"{ready['argv_chars']} chars ({'measured' if ready['argv_measured'] else 'estimated'}, "
            f"{ready.get('skills_in_measurement', 0)} skills) vs budget {ARGV_BUDGET} / "
            f"limit {ARGV_LIMIT}")
    if not ready["ok"]:
        logger.error(f"SPAWN BUDGET FAILED — {line}: {ready.get('error')}")
        raise RuntimeError(f"The Agent cannot spawn turns: {ready.get('error')}")
    logger.info(line)
    return ready


assert_spawn_budget()


async def run_turn(prompt: str, session_id: Optional[str],
                   user_ctx: dict, tool_scope: str = "full") -> AsyncIterator[dict]:
    """
    Run one conversation turn; yield UI events:
      {"type": "text", "text": ...}
      {"type": "tool", "name": ..., "input": {...}}
      {"type": "result", "session_id": ..., "ok": bool, "subtype": ..., "cost_usd": ...}
      {"type": "error", "error": ...}
    """
    # Expose the conversation id to tools (schedule_agent_task captures "the
    # chat I was asked from"). On a NEW session the id arrives with the SDK's
    # init message and is set then — the contextvar holds this same dict, so
    # tools called later in the turn see it.
    user_ctx["session_id"] = session_id or None
    reset_coverage(user_ctx)     # this turn's search coverage starts empty
    CURRENT_USER.set(user_ctx)
    logger.info(f"turn start user={user_ctx.get('username')} "
                f"session={session_id or '(new)'} prompt={prompt[:200]!r}")
    # Turn counter + optional daily cap (all-users D2/D6): EVERY turn converges
    # here (chat, side threads, /api/run, email, portal watch), so this is the
    # one place to count. Refusal happens BEFORE any LLM call; the counter
    # itself fails open (usage_store logs and allows on any store error).
    import usage_store
    allowed_turn, cap_note = usage_store.count_turn(user_ctx)
    if not allowed_turn:
        yield {"type": "text", "text": cap_note}
        yield {"type": "result", "session_id": session_id, "ok": False,
               "subtype": "turn_limit", "cost_usd": 0}
        return
    # Mount this user's skills view: product + tenant + their groups + private.
    uid = int(user_ctx.get("user_id") or 0)
    skill_names = None
    try:
        import readthrough
        import skills_mount
        gids = readthrough.user_group_ids(uid)
        ws = skills_mount.build_user_workspace(uid, gids)
        skill_names = sorted({s["name"] for s in skills_mount.list_skills(uid, gids)})
    except Exception as e:
        logger.warning(f"skills mount failed (continuing without): {e}")
        ws = None
    new_session_id = session_id
    marked = None                # session id this turn holds in-flight
    if session_id:
        mark_inflight(session_id)
        marked = session_id
    all_text = []                # for the mutation-claim guard
    tool_names = {}              # tool_use_id -> tool name
    mutation_succeeded = False
    try:
        async for message in query(prompt=prompt,
                                   options=build_options(session_id, tool_scope,
                                                         cwd=ws,
                                                         role=int(user_ctx.get("role") or 0),
                                                         skill_names=skill_names)):
            if isinstance(message, SystemMessage):
                if getattr(message, "subtype", "") == "init":
                    init_data = getattr(message, "data", {}) or {}
                    sid = init_data.get("session_id")
                    if sid:
                        new_session_id = sid
                        user_ctx["session_id"] = sid
                        if not marked:
                            mark_inflight(sid)
                            marked = sid
                    # Mounted-tool inventory (names only, no schemas, no
                    # secrets): the SDK's init carries the tools this turn
                    # can actually call and the MCP servers it connected.
                    # The per-tool smoke (pack 20 T-*) compares it with the
                    # build's expected set, so a tool that silently fell off
                    # an install is one row, not a mystery.
                    try:
                        names = [str(n).replace("mcp__aihub__", "")
                                 for n in (init_data.get("tools") or [])]
                        servers = [{"name": s.get("name"), "status": s.get("status")}
                                   if isinstance(s, dict) else str(s)
                                   for s in (init_data.get("mcp_servers") or [])]
                        yield {"type": "init", "tools": names, "mcp_servers": servers,
                               "model": display_model(init_data.get("model"))}
                    except Exception:
                        pass
            elif isinstance(message, AssistantMessage):
                # An API failure arrives as an assistant message flagged
                # .error, its text written by the CLI (it can name the model):
                # mask model ids there — the model's own replies stay as written.
                api_error = bool(getattr(message, "error", None))
                for block in message.content:
                    if hasattr(block, "text") and getattr(block, "text", None):
                        text = mask_model_ids(block.text) if api_error else block.text
                        if api_error and note_context_1m_refused(block.text):
                            # the larger window was refused: it is off from here on
                            text += ("\n\nThe larger context window is not available for "
                                     "this model on this account. It has been switched off; "
                                     "please send your message again.")
                        all_text.append(text)
                        yield {"type": "text", "text": text}
                    elif hasattr(block, "name"):
                        bid = getattr(block, "id", "") or ""
                        bname = getattr(block, "name", "?")
                        short = bname.replace("mcp__aihub__", "")
                        tool_names[bid] = short
                        tool_input = dict(getattr(block, "input", {}) or {})
                        for field in SENSITIVE_TOOL_FIELDS.get(short, ()):
                            if field in tool_input:
                                tool_input[field] = "•••redacted•••"
                        yield {"type": "tool", "id": bid, "name": bname,
                               "input": tool_input}
            elif UserMessage is not None and isinstance(message, UserMessage):
                # Tool results: surface completion + honest ok/failed per call
                for block in (getattr(message, "content", None) or []):
                    if ToolResultBlock is not None and isinstance(block, ToolResultBlock):
                        parts = getattr(block, "content", None)
                        preview = ""
                        if isinstance(parts, str):
                            preview = parts
                        elif isinstance(parts, list):
                            preview = " ".join(
                                p.get("text", "") if isinstance(p, dict)
                                else str(getattr(p, "text", "")) for p in parts)
                        rid = getattr(block, "tool_use_id", "") or ""
                        ok = not bool(getattr(block, "is_error", False))
                        if ok and tool_names.get(rid) in MUTATING_TOOLS:
                            mutation_succeeded = True
                        yield {"type": "tool_result", "id": rid, "ok": ok,
                               "preview": preview.strip()[:600]}
            elif isinstance(message, ResultMessage):
                new_session_id = getattr(message, "session_id", None) or new_session_id
                subtype = getattr(message, "subtype", "")
                ok = subtype == "success"
                cost = getattr(message, "total_cost_usd", None)
                # AIHUB-0048-class guard: claimed change without a successful
                # mutating tool this turn — flag it, loudly and deterministically.
                if claims_completed_mutation("\n".join(all_text)) and not mutation_succeeded:
                    warning = ("This reply claims a completed change, but no "
                               "mutating tool succeeded in this turn — treat the "
                               "claim as UNVERIFIED and ask the agent to show the "
                               "tool evidence.")
                    logger.warning(f"MUTATION-CLAIM GUARD user="
                                   f"{user_ctx.get('username')} session="
                                   f"{new_session_id}: {warning}")
                    yield {"type": "guard", "warning": warning}
                logger.info(f"turn done user={user_ctx.get('username')} "
                            f"session={new_session_id} subtype={subtype} cost={cost}")
                yield {"type": "result", "session_id": new_session_id,
                       "ok": ok, "subtype": subtype, "cost_usd": cost}
    except Exception as e:
        # query() raises after yielding an error result; surface honestly.
        logger.error(f"turn error user={user_ctx.get('username')} "
                     f"session={new_session_id}: {e}")
        note_context_1m_refused(str(e))
        yield {"type": "error", "error": mask_model_ids(str(e)),
               "session_id": new_session_id}
    finally:
        if marked:
            clear_inflight(marked)
