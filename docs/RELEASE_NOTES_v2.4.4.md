# AI Hub v2.4.4

Includes everything released since v2.4.3.

## Workflows

- **Workflows built by The Agent or the AI Builder work on their first file far more often.** Four faults in the workflow engine made a newly built workflow fail, or finish without part of its result, and the run did not always say so:

  - **Automation step: the list of produced files.** When an automation saved its files in a folder given to it as an input, the step's **Files Variable** was empty. It now lists those files. A step whose automation saves in its own run folder gives the same list as before.
  - **Set Variable with "Evaluate as Expression": a variable inside quotes** (`'${name}.txt'`) gave the variable's name. It now gives its value.
  - **An expression that cannot be calculated now fails the step.** Examples are the first item of an empty list, or a misspelled variable. The workflow follows the step's Fail connection, and the error names the values the expression had. Before, the text of the expression itself was used as the value and the run carried on, for example with a file named after the expression. Plain text in a field with the box ticked is still used as text.
  - **File step: writing one field of an earlier result.** The step can now save a single field, such as the summary an AI Extract step returned (`${invoice.Summary}`). Before, this always failed. If the field is missing or empty the step still fails, and the message lists the fields there are.

- **Dates in expressions.** `datetime` can be used in a Set Variable expression, for example `datetime.now().strftime('%Y%m%d')`. A date result is stored as text.

## The Agent

- **The Agent can list your automations directly.** When it was asked to build a workflow around an automation, it sometimes called a tool that does not exist, which showed as a red line in the chat. It now has a tool for this, with an optional search by name.

## Upgrade notes

Run the v2.4.4 installer, restart the AI Hub services and hard-refresh your browser (Ctrl+Shift+R). No database migration is required.

**Changes in behaviour after the upgrade**

- **Workflow expressions:** a Set Variable step whose expression cannot be calculated now fails instead of passing the expression's text on. With no Fail connection the run stops there; inside a loop only that item ends and the loop goes on to the next. Runs that failed silently before will now show the failure. `WORKFLOW_STRICT_FORMULAS=false` restores the old behaviour.

**New optional settings** (none has to be added; each is shown with its default)

| Setting | Default | What it does |
|---|---|---|
| `WORKFLOW_STRICT_FORMULAS` | `true` | `false` = a Set Variable expression that cannot be calculated passes its own text on, as before this release |
| `WORKFLOW_FILES_FROM_INPUT_FOLDERS` | `true` | `false` = an Automation step lists only the files in its own run folder, as before this release |

A change to `.env` takes effect when the AI Hub services are restarted.
