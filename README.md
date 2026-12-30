# n8n Workflow Debugger

A [Claude Code](https://claude.com/claude-code) skill that finds why an n8n workflow misbehaves, names the node
responsible, and proposes the smallest fix with a test. Nothing is changed until the workflow owner approves.

Skill 9, built to section 13.9 of the Skill and Automation Specifications. Built with Claude Code.

## Status

**Working, version 1.** It meets both acceptance criteria in section 13.9: find the cause of three past real
failures, and redact credentials. See [Test results](#test-results) and [Known limitations](#known-limitations).

## Features

- **Workflow map:** the path from trigger to output, including branches, error paths and AI connections.
- **First point of failure:** compares a failed run with a good one to find where the data first goes wrong.
- **Common causes:** expression paths, items versus arrays, merge mode, Execute Once, retries, webhook timing,
  credentials and silent failures.
- **Evidence labels:** every cause is marked Confirmed, Likely or Insufficient evidence.
- **Approval gate:** every fix has a status: Proposed, Approved, Applied, Verified, Failed or Refused.
- **Three-failure report:** a structured report when one workflow has three failed runs.
- **Redaction:** hides credentials and common personal data before Claude sees the run data.

## Installation

You need Claude Code and Python 3 (tested with 3.12). The skill has no other dependencies.

Put this folder in your personal skills folder, so that `SKILL.md` ends up here:

| System | Location |
|---|---|
| Windows | `%USERPROFILE%\.claude\skills\n8n-workflow-debugger\SKILL.md` |
| macOS or Linux | `~/.claude/skills/n8n-workflow-debugger/SKILL.md` |

Then start a new Claude Code session. To check that it loaded, ask "What skills do you have for n8n?"

If your system uses `python3` instead of `python`, use `python3` in the commands below.

## Required inputs

1. The workflow JSON
2. One failed run and one good run, with input and output data
3. The error message
4. What the workflow should do

If something is missing, the skill continues and says what it can't prove.

The best source is n8n's API, because each run file also contains the workflow as it was when it ran:

```text
GET https://<your-n8n-address>/api/v1/executions/<run-id>?includeData=true
Header: X-N8N-API-KEY
```

**Run files are unredacted.** Save them outside this repository and any cloud-synced folder, and delete them when
you finish.

## How to use it

Ask Claude Code a question such as:

> Why is this workflow failing? run-2.json is the failed run and run-1.json is a good one. Every order should be
> sent with its customer.

Claude replies with the cause, the evidence, a proposed fix and a test, then waits for your approval.

You can also run the parser by itself. It only reads files, and prints redacted JSON:

```bash
python scripts/parse_workflow.py run-2.json --failed run-2.json --good run-1.json
python scripts/parse_workflow.py run-2.json --failed run-2.json --show-node "Node name"
```

## Running the tests

From this folder:

```bash
python -m pip install pytest
python -m pytest
```

Or without installing anything:

```bash
python -m unittest discover tests
```

## Test results

**Automated tests, 30 December 2026:** 30 passed, 0 failed (Python 3.12.10, pytest 9.2.0, Windows 11). They use
made-up data only and cover JSON parsing, connections, branches, expressions, run comparison and redaction. They test
the parser, not Claude's written diagnosis.

**Real failures:** four distinct failures from real workflows, kept separate from the automated tests.

| Failure | Cause found | Result after the fix |
|---|---|---|
| AI step failed | The AI model had been withdrawn by its provider | Workflow ran successfully |
| Lead search failed (two runs) | No API credential was selected | Workflow ran successfully |
| Lead search failed again | The API rejected the credential | Workflow ran successfully |
| Run showed "success" but a subscriber was missing | The service refused the request (no paid plan), and the workflow hid the error | Workflow ran successfully with that step turned off |

**Independent loading:** in a new session in an unrelated folder, Claude Code chose the skill without being told its
name. It found the faulty node in a made-up failure, changed nothing and asked for approval.

## Safety controls

- **No approval, no change.** Fixes go to a test copy first, and a new or changed fix needs new approval.
- **Live workflows are off limits.** The skill's instructions tell Claude never to edit them.
- **The parser is read-only.** It uses only Python's standard library, makes no network calls and writes no files.
- **Secrets stay in n8n.** The skill never asks for a credential in chat and never invents one.
- **Errors don't leak data.** If the parser crashes, it hides the details, because they could contain run data.
- **`.gitignore` blocks** `.json`, `.env` and key files, so run data isn't committed by accident.

## Known limitations

- **Redaction isn't perfect.** It can miss names in free text and secrets in unusual formats. Business names aren't
  hidden.
- **The approval gate is an instruction to Claude, not a technical lock.** During testing, Claude made six
  one-setting edits to original workflows. The owner directly approved each change, although the skill's own rule is
  never to edit a live workflow.
- **It doesn't monitor n8n.** The three-failure report is written only when someone uses the skill.
- **Duplicate-record problems** have been tested only with made-up data.
- **n8n's API isn't available on its free trial.** The parser also refuses n8n's packed database format.

## Files

```text
n8n-workflow-debugger/
├── SKILL.md                      Instructions Claude follows
├── README.md
├── .gitignore
├── references/
│   └── common-failures.md        Common causes, checks and fixes
├── scripts/
│   └── parse_workflow.py         Read-only parser with redaction
└── tests/
    └── test_parse_workflow.py    Automated tests (made-up data)
```
