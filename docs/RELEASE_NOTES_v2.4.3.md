# AI Hub v2.4.3

Includes everything released since v2.4.2.

## Sign-in

- **The site's address opens on the sign-in page.** Someone who is not signed in and opens the site's address is taken to the sign-in page. Before this release they saw the public landing page. Signed-in users are not affected: they go to the dashboard or The Agent as before. Logout lands on the sign-in page too, and still ends The Agent in that browser. To bring the landing page back, set `HOME_REDIRECT_TO_LOGIN=false`.

  Do this with the setting, not with a redirect rule in the web server in front of AI Hub. A rule there cannot tell who is signed in, so it sends people round in a loop after they sign in.

- **Single sign-on happens without the sign-in page.** Where one single sign-on (SAML) provider is switched on, a person who is not signed in is sent straight to it instead of seeing the sign-in page and clicking **Sign in with ...**. Someone the identity provider already knows lands in AI Hub directly; anyone else signs in on the identity provider's page. To go back to the sign-in page with its button, set `SSO_AUTO_SIGN_IN=false`.

  What to know:

  - **Local accounts, including the built-in `admin`:** open `/login?local=1` (for example `https://aihub.yourcompany.com/login?local=1`). That address always shows the sign-in page.
  - **After Logout** the sign-in page stays on screen in that browser until someone signs in again. Otherwise the identity provider, which still knows the person, would sign them straight back in.
  - **If a sign-in does not complete,** the browser is shown the sign-in page, not sent round again.
  - **When it does not apply:** more than one single sign-on provider is switched on (the person has to choose), the provider is not fully set up, or AI Hub is reached over plain http. The sign-in page is shown as before.
  - **Shared computers:** a person who is still signed in to the identity provider in that browser is signed in to AI Hub without being asked. People who share a computer should log out of AI Hub and of the identity provider, or close the browser.
  - Active Directory (LDAP) sign-in uses the password form and is not affected.

## Workflows

- **Workflows built by The Agent or the AI Builder work on their first file more often.** Three faults in the workflow engine made a newly built workflow fail, or finish without part of its result, and the run did not say so:

  - **Automation step: the list of produced files.** When an automation saved its files in a folder given to it as an input, the step's **Files Variable** was empty. It now lists those files. A step whose automation saves in its own run folder gives the same list as before.
  - **Set Variable with "Evaluate as Expression": a variable inside quotes** (`'${name}.txt'`) gave the variable's name. It now gives its value.
  - **An expression that cannot be calculated now fails the step.** Examples are the first item of an empty list, or a misspelled variable. The workflow follows the step's Fail connection, and the error names the values the expression had. Before, the text of the expression itself was used as the value and the run carried on, for example with a file named after the expression. Plain text in a field with the box ticked is still used as text.

- **Dates in expressions.** `datetime` can be used in a Set Variable expression, for example `datetime.now().strftime('%Y%m%d')`. A date result is stored as text.

## Scheduled workflows

- **A scheduled run is skipped while the previous run is still in progress.** A schedule used to start its workflow at every scheduled time, whether or not the earlier run had finished. A run that took longer than the interval was then joined by a second run working on the same files. Now, when a run of that workflow is still in progress at the scheduled time, the new run is skipped and the schedule carries on at its next time.

  - **It is a setting of each schedule, on by default.** Workflow Monitor → Schedules → Add or Edit has a tick box, **Skip a run while the previous run is still in progress**. Untick it for a workflow whose runs are meant to overlap. Schedules created before this release have it on.
  - **A skipped run is shown.** The schedule's entry in the list shows **Skipped**, the time and the reason until the next run starts, and the run is recorded in the schedule history with the status `skipped`. A skipped run does not count towards **Maximum Executions**.
  - **What counts as in progress:** any run of the same workflow that has not finished, whoever started it. That includes a run that is paused or waiting for an approval. Set `SCHEDULE_SKIP_IF_PAUSED=false` if paused and waiting runs should not hold a schedule back.
  - **What is not affected:** runs started by a person, by an API call, by an e-mail or by a file drop start as before, including while a scheduled run is in progress.
  - **After a restart** of the AI Hub services no run is in progress, so the next scheduled run starts.
  - To switch the rule off for every schedule, set `SCHEDULE_SKIP_IF_RUNNING=false`.

## Database connection

- **The chosen database driver is checked at start.** The ODBC driver used to be picked from what is installed on the server, not from what connects. Each service now opens one connection with the chosen driver when it starts. If that fails and the other known SQL Server driver connects, that one is used for the run, and a message names both drivers, the reason and the setting that fixes the choice. If neither connects, the message lists the server, the database, the user and each driver's own error.
- **Start-up messages no longer show secrets.** The "Override applied" lines printed at start leave out passwords, keys, tokens and the password inside a connection string.

## Upgrade notes

Run the v2.4.3 installer, restart the AI Hub services and hard-refresh your browser (Ctrl+Shift+R). No database migration is required.

**Changes in behaviour after the upgrade**

- **The site's address:** signed-out visitors now get the sign-in page instead of the landing page. `HOME_REDIRECT_TO_LOGIN=false` restores the landing page.
- **Installs with single sign-on (SAML) switched on:** signed-out visitors are sent to the identity provider without seeing the sign-in page. Tell whoever uses a local account, the built-in `admin` included, to use `/login?local=1`. `SSO_AUTO_SIGN_IN=false` restores the sign-in page with its button.
- **Scheduled workflows:** a scheduled run no longer starts while an earlier run of the same workflow is still in progress, and that includes a run waiting for an approval. Check any workflow that is scheduled more often than its runs take, or that waits for approvals: if its runs are meant to overlap, untick **Skip a run while the previous run is still in progress** on its schedule. `SCHEDULE_SKIP_IF_RUNNING=false` restores the old behaviour for every schedule.
- **Workflow expressions:** a Set Variable step whose expression cannot be calculated now fails instead of passing the expression's text on. With no Fail connection the run stops there; inside a loop only that item ends and the loop goes on to the next. Runs that failed silently before will now show the failure. `WORKFLOW_STRICT_FORMULAS=false` restores the old behaviour.

**New optional settings** (none has to be added; each is shown with its default)

| Setting | Default | What it does |
|---|---|---|
| `HOME_REDIRECT_TO_LOGIN` | `true` | `false` = a visitor who is not signed in sees the public landing page at the site's address |
| `SSO_AUTO_SIGN_IN` | `true` | `false` = the sign-in page is always shown, with its **Sign in with ...** button |
| `DB_DRIVER_CHECK` | `true` | `false` = do not test the database driver at start |
| `DB_DRIVER_CHECK_TIMEOUT` | `10` | Seconds the driver test waits for a connection |
| `SCHEDULE_SKIP_IF_RUNNING` | `true` | `false` = scheduled workflow runs always start, as before this release; the tick box on a schedule then has no effect |
| `SCHEDULE_SKIP_IF_PAUSED` | `true` | `false` = a run that is paused or waiting for an approval does not hold back the next scheduled run |
| `WORKFLOW_STRICT_FORMULAS` | `true` | `false` = a Set Variable expression that cannot be calculated passes its own text on, as before this release |
| `WORKFLOW_FILES_FROM_INPUT_FOLDERS` | `true` | `false` = an Automation step lists only the files in its own run folder, as before this release |

A change to `.env` takes effect when the AI Hub services are restarted.
