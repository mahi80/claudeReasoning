# claudeReasoning

[![ci](https://github.com/mahi80/claudeReasoning/actions/workflows/ci.yml/badge.svg)](https://github.com/mahi80/claudeReasoning/actions/workflows/ci.yml)

A small, readable agent harness in the style Claude itself runs in, built to work with
open-weight models (Gemma 4, Mistral Small 4, DeepSeek V4-Flash and V4.1-Flash) served by vLLM on
Runpod on-demand Pods. It comes with a chat UI, on-demand GPU start and stop, and a
design document that explains every part.

> **Status.** Local automated checks use mock model/Runpod endpoints. The current
> local fixes were separately revalidated on one B300 with DeepSeek V4-Flash and
> vLLM 0.34.0 on 27 November 2026, using an uncommitted snapshot based on `f00e4ea`.
> Decode CUDA graphs replaced eager execution: the original workflow passed 17/17
> checks with independent PASS in 63.9 seconds under the unchanged 600-second limit.
> Four selected cases at low/medium passed 8/8 under the original 90-second limits.
> Failed eager baselines are preserved. This is not a full 19-case benchmark or
> production-readiness evidence; see [`infra/runpod.md`](infra/runpod.md) for the
> tested configuration, safety checks and remaining deployment-specific limits.

## What is in here

| Path | What it holds |
|---|---|
| [`docs/agent-harness-open-models-runpod.docx`](docs/agent-harness-open-models-runpod.docx) | The design document: how the reference harness works, architecture, model options, Runpod sizing and cost, implementation guide, reliability, security, delivery plan, sources |
| [`harness/mini_harness.py`](harness/mini_harness.py) | The agent loop, tools, subagents, skills, plan, checkpoints, bounded context, effort levels and trace |
| [`harness/mcp_bridge.py`](harness/mcp_bridge.py) | MCP servers as harness tools (mcp SDK 2.x) |
| [`harness/pod_manager.py`](harness/pod_manager.py) | Start the Runpod pod on demand, wait for `/health`, stop it when idle |
| [`harness/run_evals.py`](harness/run_evals.py) | Replay a task file and report pass rate, steps, tokens and tool failures, one line per effort level |
| [`harness/smoke_test.py`](harness/smoke_test.py) | Proves an endpoint returns parsed tool calls and that the thinking switch works |
| [`harness/deliver.py`](harness/deliver.py) | Delivery stage runner: plan, platform, build, pipeline and quality stages, each judged by a gate written in code |
| [`harness/delivery_tools.py`](harness/delivery_tools.py) | Guarded delivery tools: pre-approved checks, local commits, one approved push that opens the pull request |
| [`harness/checks/adr_lint.py`](harness/checks/adr_lint.py) | Lint for architecture decision records: file names, template, index |
| [`skills/`](skills) | Skills the model loads on demand, including the seven delivery skills |
| [`app/server.py`](app/server.py) | HTMX chat UI on FastAPI: live progress, plan checklist, approvals, effort picker |
| [`infra/runpod.md`](infra/runpod.md) | Pod template, serve commands per model, prices and monthly cost |
| [`tests/`](tests) | Mock model/provider/Runpod endpoints and `run_offline.py`, which discovers and runs test scripts one by one |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | CI: the offline suites on Ubuntu and Windows and the browser suite in Chrome, on every pull request |

## How it works

![The loop and the four things it can reach](docs/img/fig_loop.png)

There is no graph framework. One loop does everything:

1. The model gets the rules, a list of tools with descriptions, and the task.
2. It replies with text or with tool calls.
3. The harness runs the calls and appends the results.
4. Repeat until the model answers in plain text.

**How it decides which tools, skills and subagents to use.** Nothing is hard-coded. The
model matches each sub-task against the tool descriptions, loads a skill only when its
one-line summary fits, and delegates to a worker agent when a chunk is independent or
heavy. Each worker gets an explicit minimal tool list from its parent's capabilities;
it cannot gain tools, spawn another worker or change the main plan. Workers with
`load_skill` also see the skill index. Configured MCP tools participate in the same
routing and approval policy. The model re-decides after every result; descriptions and
`orchestrator_system()` are the routing logic.

**Long-running tasks** use the same rule, with four supports: a plan the model keeps
updating (`update_plan`, pinned into every prompt), skills loaded late, subagents that
keep the main context small, and a checkpoint after every step so a stopped run can
resume.

**Context is checked before every model request**, including summary requests. A
conservative serialized-JSON byte estimate includes messages and tool schemas, with
space reserved for the reply and 4,096 tokens of template overhead. This is not exact
model tokenization. Older history and oversized tool results are compacted without
orphaning tool replies; an oversized pinned task, plan or schema fails clearly instead
of silently truncating instructions. Extra request fields cannot override messages,
tools or reply limits.

**Open models call tools less reliably**, so the harness feeds every failure back as
text the model can act on: bad JSON, unknown tools, repeated calls, denied actions.

## Effort levels

Claude takes an effort level with each request (low, medium, high, xhigh, max) and was
trained to follow it. An open model was not, so the harness builds the same dial from
parts it controls. Pick a level per task with `--effort`, the `effort=` argument of
`run_agent`, or the picker in the chat UI. Medium is the default.

| Level | Model's own thinking | Steps | Reply tokens | Workers | Self-check | Review correction rounds |
|---|---|---|---|---|---|---|
| `low` | Off, and no think tool | 8 | 4,096 | None | No | 0 |
| `medium` | First step, and the step after a failed tool call | 20 | 4,096 | 2 | No | 0 |
| `high` | Every call | 40 | 8,192 | 4 | Yes | 0 |
| `xhigh` | Every call | 80 | 8,192 | 6 | Yes | 1 |
| `max` | Every call, in the model's deepest mode | 150 | 16,384 | 8 | Yes | 2 |

What sits behind the columns, all in `harness/mini_harness.py`:

- **The model's own thinking** uses `LLM_THINKING`, a JSON map of request fields for
  `off`, `on` and optionally `max` and `brief`. The default `LLM_THINKING_SCOPE=step`
  switches medium effort on its first step and after failed tools. Use `task` for
  conversation-level thinking: medium then uses `brief` throughout, or `on` if no
  `brief` is defined; low stays off and high stays on. The fields differ per model;
  [`infra/runpod.md`](infra/runpod.md) has them for each supported preset.
- **One line of guidance per level** is added to every system prompt (`GUIDANCE`).
- **A `think` tool** gives the model a place to reason between tool calls.
- **Self-check** (high and above): before an answer is accepted, the model checks it
  against the task and replies exactly CONFIRMED or gives the full corrected answer.
- **Independent review** (xhigh, max): a fresh-context agent with read-only tools must
  return PASS alone on its first non-empty line (case-insensitive). Any other verdict,
  including an empty or unfinished review, rejects the answer. Xhigh allows one
  correction round and max allows two; every corrected answer is reviewed again.
  Exhausting the budget returns an explicit stopped result, not an unreviewed draft.
  The reviewer receives runtime-observed tool arguments/results, including loaded skills
  and worker calls, alongside the task and answer, but not the coordinator's reasoning.
  It still inspects workspace artifacts; clipped evidence is explicitly incomplete.
  Checkpoints preserve these observations across compaction and manual resume, and the
  trace records reviewer verdicts for diagnosis.
- **Escalation** (`--escalate`, `run_escalating`): start cheap and climb a level when a
  run stalls or a check you supply rejects the answer.

Choose a level from data, not by feel:

```bash
AGENT_WORKSPACE=/tmp/eval-workspace python harness/run_evals.py evals/tasks.agent.jsonl 3 \
    --effort low medium high
```

The last lines of the output give pass rate, steps and output tokens per level.
`evals/tasks.agent.jsonl` contains 19 cases; `evals/tasks.example.jsonl` is the smaller
example. Add `--delivery evals/delivery.evals.json` to give the agent the `run_checks`
tool with a `tests` check, which the last case, `make-tests-pass`, is written for: it
measures whether the model can make a failing test suite pass when it can run the tests
itself, the skill the delivery stages depend on. `--shard 0/2` and `--shard 1/2` split cases over two processes; use different
workspace, trace and checkpoint paths for each process. This runner reuses the workspace
for each case, so only the last case's workspace remains; retain the report and trace for
previous attempts. Failed or stopped runs always fail grading, even if their files
satisfy an artifact-only check. A run whose last independent review
could not fit the reviewer's context window counts as invalid, not failed: that limit
is the harness's, not the model's.

`evals/tasks.coding.jsonl` is a separate ten-task, Python-standard-library coding set:
interval merging, pagination, CSV currency totals, TTL expiry, a multi-file API rename,
retry repair, atomic config replacement, dependency ordering, a transactional SQLite
migration, and a shared-classifier refactor. Every workspace includes `_check.py`;
`evals/delivery.coding.json` exposes it as `run_checks("tests")`. The final grader runs
trusted public tests plus additional cases, rejects changes to the supplied check,
and requires the test process to finish all checks, not just exit zero. These checks
are not a security sandbox for hostile code.
Reference fixes and deliberately broken alternatives stay in `evals/coding_cases.py`,
not in the exported workspace files. Regenerate the export with
`python evals/coding_cases.py` and validate it offline with
`python tests/run_offline.py coding_cases`. Validation exercises broken starters,
reference fixes, near misses, alternative implementations and fail/repair/rerun cycles;
it makes no model, provider or GPU calls. This validates the benchmark, not model coding
ability. Default replay uses the orchestrator. Add `--coding` with the delivery config
to run the same coding executor as chat and terminal: implementation, required gate
checks, read-only independent review, then the operator's final grader. A rejected,
failed or stopped executor cannot pass merely because its files satisfy the grader.
Reports separate executor status from final grading and include reviewer/check results.
This evaluates fresh tasks, not restart/cancel/resume or ten-user capacity.

Prepare a model comparison without inference or check execution:

```bash
export AGENT_WORKSPACE=/tmp/coding-eval-workspace
export AGENT_MAX_SECONDS=900 AGENT_MAX_TOTAL_TOKENS=100000 LLM_CALL_TIMEOUT=600
export LLM_CONTEXT_WINDOW=32768 AGENT_CONTEXT_BUDGET=24000
export LLM_TEMPERATURE=1.0 LLM_THINKING_SCOPE=task LLM_KEEP_REASONING=1
for checkpoint in deepseek-ai/DeepSeek-V4-Flash-0731 deepseek-ai/DeepSeek-V4.1-Flash-1017; do
  AGENT_EVAL_CHECKPOINT="$checkpoint" python harness/run_evals.py evals/tasks.coding.jsonl 3 \
    --coding --delivery evals/delivery.coding.json --effort high --dry-run
done
```

`--dry-run` reports planned runs and settings without changing the workspace or calling
a model. Each model has 30 planned runs. Reports fingerprint the task set, delivery
config, thinking config and extra request body, and record effective token, time,
context, worker and step limits. `AGENT_EVAL_CHECKPOINT` and `AGENT_EVAL_REVISION` are
operator-declared labels, not proof of the server's weights. Before an approved live
comparison, pin and verify each served weight revision, select its matching thinking
protocol, and keep task/effort/time/token budgets identical. Use separate workspace,
trace and checkpoint paths per model and save the JSON reports; only then remove
`--dry-run`. Model-specific reasoning controls need not have identical JSON, but their
settings must be documented. No GPU installation or provisioning is performed here.

None of this adds reasoning ability the model does not have. It helps a model use what
it has: fewer slips, fewer early exits, a second look. If high effort still fails your
evals, the next move is a stronger model, not a higher level.

## Quick start

Needs Python 3.11 or newer. The local checks were run on Windows with Python 3.14.
If your system Python is older, `uv` adds a newer one beside it:

```bash
pip install uv && uv python install 3.13
uv venv --python 3.13 .venv && source .venv/bin/activate
uv pip install -r requirements.txt
```

Otherwise:

```bash
pip install -r requirements.txt

python tests/run_offline.py       # every suite below except the browser one, one result line per script
python tests/test_harness.py      # tools, context, review evidence, MCP config, workers and budgets
python tests/test_evals.py        # grading, failure scoring, effort comparison and --delivery
python tests/test_eval_cases.py   # task graders, reference solutions and near-misses
python tests/test_app.py          # chat UI, pod manager, approvals and budget deadlines
python tests/test_delivery.py     # delivery config, guarded tools, ADR lint, gate and all five stages (needs git)
python tests/run_offline.py coding code_cli coding_app integrations access process_runner
python tests/run_offline.py review_evidence checkpoints eval_outcomes coding_cases pod_manager
python tests/run_offline.py --browser  # browser flows, including skills, workers, approvals and coding outcomes
```

`tests/run_offline.py` runs each script in its own process and ends with a table of
results; `--browser` runs only the browser suite and counts a skip as a failure, and a
name such as `delivery` runs one script. GitHub Actions runs the same commands on every
pull request and every push to `main` ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):
the offline suites on Ubuntu with Python 3.11 and 3.14 and on Windows with Python 3.14,
and the browser suite against the Chrome installed on the Ubuntu runner.

On 15 December 2026, at `1acd3c2`, the 16 offline scripts (783 checks) passed in CI on
Ubuntu with Python 3.11 and 3.14 and on Windows with Python 3.14, and the 33 browser
checks passed in headless Chrome on Ubuntu. Browser checks additionally need
`pip install playwright` and installed Chrome or Chromium. Missing prerequisites produce
a skip, not verification. If HTTPX rejects an IPv6 entry in your proxy exclusions, run
local checks with `NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost` for that
process only.

### Run it against your own model

1. Serve a model. [`infra/runpod.md`](infra/runpod.md) has the pod template and the
   `vllm serve` command for each model.
2. Check the endpoint, then give the agent a task:

```bash
export LLM_BASE_URL=https://<POD_ID>-8000.proxy.runpod.net/v1
export LLM_API_KEY=<your vLLM key>
export LLM_MODEL=agent-model

# Gemma 4: how to switch thinking, and the server's --max-model-len
export LLM_THINKING='{"off": {"chat_template_kwargs": {"enable_thinking": false}},
                      "on":  {"chat_template_kwargs": {"enable_thinking": true}}}'
export LLM_KEEP_REASONING=1
export LLM_CONTEXT_WINDOW=32768

python harness/smoke_test.py
python harness/mini_harness.py "Create notes/todo.md with three items and read it back"
python harness/mini_harness.py --effort high "Compare the two files in notes/ and list the differences"
python harness/mini_harness.py --resume "Create notes/todo.md with three items and read it back"
```

`--effort` takes `low`, `medium` (the default), `high`, `xhigh` or `max`. `--resume`
continues the same task from its last checkpoint, for example after the step limit or a
stopped pod. `--escalate` starts at the given level and climbs one level each time a run
stalls. With `LLM_THINKING` set, the smoke test also fails if a fragment does not switch
the model's thinking.

3. Or use the authenticated chat UI. Save an operator-owned file outside
`AGENT_WORKSPACE`, for example `/etc/agent/chat-access.json`:

```json
{
  "tenant": "team",
  "origin": "http://127.0.0.1:8080",
  "users": {"alice": {"token_env": "CHAT_ALICE_TOKEN"}}
}
```

```bash
export CHAT_ALICE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AGENT_CHAT_AUTH_CONFIG=/etc/agent/chat-access.json
export RUNPOD_POD_ID=<pod id>          # optional: chat starts on demand, stops when idle
export RUNPOD_API_KEY=<runpod key>
uvicorn server:app --app-dir app --host 127.0.0.1 --port 8080
```

Open the configured origin and sign in with the operator-supplied access token.
Startup fails without `AGENT_CHAT_AUTH_CONFIG`. Browser sessions use HttpOnly,
SameSite=Strict cookies; API clients use `Authorization: Bearer <access token>`.
Requests and approvals are scoped to their owner. Use HTTPS for remote access and
an exact configured origin; a loopback cookie is not isolated from other local ports.
Users still share one workspace, with serialized execution, not separate OS sandboxes.

### Verified coding from chat and terminal

Set `AGENT_DELIVERY_CONFIG` to an operator-owned JSON file outside the workspace.
At least one check must appear in `gate`, for example:

```json
{
  "checks": {"tests": {"argv": ["python", "-I", "-m", "unittest", "discover"], "timeout": 120}},
  "gate": ["tests"]
}
```

Name a check's interpreter by its full path when the check needs a particular
environment, such as a venv with the project's test tools: on Windows a bare `python`
runs the base interpreter of the harness's own venv, without that venv's packages,
whichever python PATH finds; the config still loads only if PATH has one.

With this configuration, chat defaults to Coding mode at high effort. The shared
executor implements the task, reruns every required check, then requests an independent
read-only review. Only passing checks and an explicit first-line `PASS` accept a task.
The browser shows executor-owned Accepted/Rejected/Stopped/Failed outcomes separately
from model text; the SSE `outcome` event is not a model verdict. General mode remains
available, but also waits for the workspace lock during configured coding execution.

```bash
export AGENT_DELIVERY_CONFIG=/etc/agent/checks.json
python harness/code_cli.py --result /tmp/coding-result.json "Implement the requested change"
python harness/code_cli.py --interactive
python harness/code_cli.py --resume --run-id <previous-run-id>
```

CLI exit codes: 0 accepted, 1 rejected, 2 stopped, 3 failed, 130 interrupted.
Results, reports and configuration must remain outside the workspace. In a real
terminal each approval names its agent and a request id; type `yes <id>` for that
request. Plain `yes`, pretyped input and piped stdin cannot approve a publication.
`APPROVAL_TIMEOUT` defaults to 300 seconds and is bounded by the run deadline. Ctrl-C
invalidates pending approvals and stops the shared run; inspect changes before resuming.
The coding CLI requires an already-running model pod and never starts or stops it;
the operator remains responsible for GPU billing. Chat retains its idle watchdog.

Shell commands and checks run Python in UTF-8 mode (`PYTHONUTF8=1`) on every platform, as
their output is read as UTF-8 and the file tools write UTF-8. Python already runs that
way on Linux in these environments, which set no locale. A Python child's standard
streams, text pipes and `open()` then use UTF-8, not Windows' code page. A check that
needs the code page can list `PYTHONUTF8` in its `env`, with `PYTHONUTF8=0` exported.
Python started with `-I` or `-E`, as in the `tests` check above, ignores the variable and
keeps the code page on Windows. Where such a process and one in UTF-8 mode exchange text
through a pipe, give the `-I` or `-E` one `-X utf8` too, or decode the bytes. Eval
graders work the same way (`harness/run_evals.py`).

Checks and shell commands have bounded output (1 MiB) and process-tree cleanup on
timeout, cancellation or output overflow. Python checks set `PYTHONSAFEPATH=1`, and
workspace-owned check executables are refused. These protections do not make arbitrary
model-written tests trustworthy or provide OS isolation.

### Cancel and resume tasks

Every chat or coding task is saved as a record under `AGENT_TASKS`. Each record holds
the owner, the task text, the effort, the status, the attempt count, the answer, the
check results, the review and the tokens used. In the chat UI:

- An active task has a **Cancel** button. Cancelling stops the task at the next step
  boundary or approval, and records it as cancelled.
- A stopped, cancelled, interrupted or failed task has a **Resume** button.
- The page lists your last ten tasks after a reload. Other users cannot see them, or
  cancel or resume them.
- When the server restarts, tasks that were still queued or running are marked
  interrupted.

In the terminal:

```bash
python harness/code_cli.py --run-id fix-login "Fix the login redirect and add a test"
python harness/code_cli.py --tasks                            # id, status, attempt, effort, time, task
python harness/code_cli.py --resume --run-id fix-login        # same text and effort, next attempt
python harness/code_cli.py --resume --force --run-id fix-login  # only if the earlier process crashed
```

Ctrl+C records the task as interrupted and prints the resume command. During execution
it stops through the shared budget so the current tool result can be checkpointed.
A resume uses that run's format-2 checkpoint and evidence journal, preserves completed
tool results, and starts fresh time and token budgets. Checks and the independent review
run again before a task can be accepted. Accepted and rejected tasks cannot be resumed;
start a new task instead. An abrupt crash can leave the last operation uncertain:
inspect provider and workspace state before repeating it; this is not exactly-once delivery.

### Approved GitHub, GitLab and Jira connectors

Use `harness/integrations.example.json` as a template and set
`AGENT_INTEGRATIONS_CONFIG` to its operator-owned path outside the workspace. Each
service explicitly allowlists repositories/projects and tools; credentials name
existing environment variables, never literal tokens. Reads within that scope are
automatic; every external write needs a fresh approval, even with `AGENT_AUTO_APPROVE=1`.
Moved Jira issues are checked against their current project and written by verified id;
reviews and commits use checked heads. Uncertain writes must be inspected, not retried.
Successful provider writes are recorded even when the execution deadline expires.

Connectors refuse to load without `AGENT_SANDBOX_COMMAND`, a JSON argv prefix used
for all checks and shell commands. It must actually isolate model-written code from
the harness's user, environment, process tree and credential files. For example, an
operator may provision a separate Linux account, then configure:

```bash
export AGENT_SANDBOX_COMMAND='["sudo", "-n", "-u", "agent-checks", "--"]'
```

Provision permissions and noninteractive execution before launch. A container wrapper
must likewise mount only the intended workspace and translate command paths correctly.
The harness validates the prefix's syntax, not its isolation: a pass-through wrapper
is not a sandbox. The test-only sandbox shim records invocation but provides no isolation.
Deleting token variables or filtering a child's environment is insufficient on Linux.

GitLab text writes refuse slash-prefixed quick-action lines outside closed triple-backtick
code blocks, including indented lines; reword them or use a closed code block. GitHub
and GitLab request bodies and commit messages refuse cross-project closing references.
Carriage returns in connector bodies/messages are refused rather than silently changing
the approved text. Tool results are untrusted data, not authorization.

### Configure MCP capabilities

MCP is opt-in: only an operator-controlled JSON configuration can launch servers or
connect them. The model cannot install a server or choose an arbitrary endpoint.
For the bundled arithmetic test server, a configuration contains:

```json
{
  "servers": {
    "demo": {
      "command": "python",
      "args": ["tests/demo_mcp_server.py"],
      "tools": ["add"]
    }
  }
}
```

Set `AGENT_MCP_CONFIG` to that file's absolute path and launch from the repository
root with the virtual environment activated. Both the CLI and chat UI connect the
configured servers and expose only allowlisted tools, named `demo__add` in this example.
All MCP calls still require approval; use the chat UI's Approve/Deny buttons. Unattended
CLI runs deny them unless explicitly configured with `AGENT_AUTO_APPROVE` in a sandbox.

A remote definition uses `url` and `tools` instead of `command` and `args`. For stdio
credentials, an optional `env` list names environment variables to pass through;
values stay in the environment, not the configuration or model prompt. Do not point
this configuration at untrusted executables. Connections close on normal CLI/UI shutdown.

### Shared execution budgets

The coordinator, workers, reviewers, compaction and effort escalation share one
execution budget. Before a model call starts, its conservative prompt estimate and
reply allowance are reserved atomically, so parallel workers cannot spend the same
remaining allowance. The reply cap shrinks to the remaining token/cost allowance
instead of rejecting a call solely because the full effort-level reply cap will not fit.
If the prompt plus even one reply token cannot fit, the run stops. Prompt estimation
remains conservative, not exact model tokenization. Complete usage releases unused
reservations; missing
usage and failed calls retain conservative accounting. Exhaustion returns a stopped
result, and escalation cannot reset the budget.

The defaults are 900 seconds and 100,000 total model tokens; `0` disables either cap.
`AGENT_MAX_COST_USD` optionally limits estimated model-token cost and requires positive
`LLM_INPUT_USD_PER_MILLION` and `LLM_OUTPUT_USD_PER_MILLION` prices for your endpoint.
Budget usage and stops are recorded in the trace. Model calls, shell execution, MCP
waits and approval waits use the remaining deadline; cancellation of in-flight remote
actions is best-effort and cannot undo their effects.

These limits cover agent execution, not Runpod rental. Chat workspace-lock waits
and startup after task submission consume its deadline; CLI/MCP configuration precedes its budget.
They are not a billing guarantee or an OS sandbox. Separate chat requests and manual
checkpoint resumes start fresh budgets; effort escalation within one invocation does not.

## Delivery stages: from a plan to a pull request

[`harness/deliver.py`](harness/deliver.py) runs the agent as the coder inside a
human-gated delivery pipeline. Each stage is one escalating run. A gate written in code,
not the model's own judgement, accepts or rejects the result, a person reviews between
stages and on the pull request, and GitHub Actions and SonarQube run on GitHub where
people read them: the agent never sees CI.

| Stage | The agent produces | The gate requires |
|---|---|---|
| `plan` | `docs/plan/features.md` from `docs/plan.md` | at least one feature marked "this run" |
| `platform` | `docs/adr/0001-platform.md` (Proposed) and the ADR index | the ADR lint, a record added or changed since the stage started |
| `build` | code and tests for the "this run" features, committed | the configured checks, the ADR lint, a clean tree ahead of the base branch |
| `pipeline` | `.github/workflows/ci.yml` and its ADR, committed | `actionlint` if configured, the ADR lint, the git state |
| `quality` | `sonar-project.properties`, the quality-gate job and its ADR, committed | the checks (`tests`, `sonar` if configured), the ADR lint, the git state |

Setup, once per target repository, on a disposable host that is not the GPU pod:

```bash
git clone --separate-git-dir=/srv/delivery/target.git https://github.com/org/repo.git /srv/delivery/repo
cp harness/delivery.example.json /srv/delivery/config.json      # edit checks, git, remote
export AGENT_WORKSPACE=/srv/delivery/repo AGENT_DELIVERY_CONFIG=/srv/delivery/config.json
export AGENT_MAX_SECONDS=3600 AGENT_MAX_TOTAL_TOKENS=400000
python harness/deliver.py --stage plan               # then read docs/plan/features.md
python harness/deliver.py --stage platform           # then accept or edit docs/adr/0001-platform.md
python harness/deliver.py --stage build --branch feature/first
GH_TOKEN=<fine-grained token: contents and pull requests on this one repository> \
    python harness/deliver.py --push-only --branch feature/first
```

In the copied config, replace the `tests` check's `python` with the full path of an
interpreter that has pytest and the target repository's dependencies (see Verified
coding from chat and terminal).

The harness checkout, its interpreter and the config stay outside the workspace. The
config pins the `checks` the model may run through the `run_checks` tool (argv lists,
timeouts, the names of environment variables each one may see; every such name must be
exported before a stage whose gate runs that check, so `sonar` needs `SONAR_TOKEN` and
`SONAR_HOST_URL`, and `actionlint` and `sonar-scanner` must be installed on the harness
host), the `gate` list, and a `git` block: the separate git dir, the remote, the base
branch, protected branch patterns, the commit author, the name of the token variable
and `config`, git settings the operator needs (a proxy, say), which are passed on the
command line. `run_checks` and `git_commit` need no approval click: the operator
pre-approved the argv, and the commit is local, on a feature branch, with hooks, system
and user configuration disabled and `.agent/` and check reports left out. Before every
git command the harness scans the configuration git would read and refuses any file
setting that could redirect a push or run a program (URL rewrites, proxies, hooks,
filters, includes, remotes named by a URL, push URLs). `git_push_pr` is the only tool
that asks for approval; it refuses a rewritten URL, the token reaches git only through
[`harness/git_credential.py`](harness/git_credential.py), which answers for the
configured host over https alone, and the pull request is opened through the GitHub
API. Run the push as its own command (`--push-only`) so the token is never in the
environment while the agent's checks execute model-written code. A rejected gate writes
`.agent/gate-report.md` and the next effort level starts from an empty transcript and
that report. A stage that must record a decision (`adr.require_changed`) is judged on
the records the agent added or changed since the stage started, in its own commits or
still uncommitted; the start is remembered across re-runs of a rejected stage. Exit codes:
0 accepted or pushed and the pull request open, 1 rejected, 2 stopped at a limit, 3 the
run failed or the arguments were wrong, 4 not pushed (not approved, branch not ready,
push or pull request failed); `--result FILE` writes the outcome as JSON. The plain CLI gained the same `--run-id` and `--result`
options and exit codes 0, 2 and 3. Console approvals need an interactive terminal;
without one every approval is refused and the model is told nobody can approve.

Seven skills carry the guidance: `delivery-workflow`, `feature-planning`,
`cloud-choice`, `adr`, `github-actions`, `sonarqube` and `coding-conventions`.
[`harness/checks/adr_lint.py`](harness/checks/adr_lint.py) enforces the ADR template,
numbering and index, in the gate and as the `adr` check the model can run itself.

What to expect: one small feature per run (two to four files of about 150 lines each)
at the 32K context; serve a 65,536 window and raise `AGENT_CONTEXT_BUDGET` for high
effort and above. Measure before you rely on it: run the eval set with
`--delivery evals/delivery.evals.json` (see Effort levels) and look at the pass rate of
`make-tests-pass` per effort level; a model that cannot make one failing test pass with
the test runner in hand will not complete a build stage either. The cloud choice is a proposal from the plan's constraints, not from
prices or accounts, and deployment belongs to the CI job with OIDC and a protected
environment, never to the agent. The model's capability on real repositories is
unmeasured: the evals are small single-folder tasks, so run a dry run against a
scratch repository first.

## From chat message to GPU and back

![Chat UI: GPU start, plan checklist and approval prompt](docs/img/ui-flow.png)

*The reference UI in headless Chrome, running against the mock endpoints.*

| # | Who acts | What happens | What the user sees |
|---|---|---|---|
| 1 | Browser (HTMX) | The form posts the task to `/chat` | Their message |
| 2 | Backend (FastAPI) | Creates a run and opens a server-sent event stream | "Queued" |
| 3 | Pod manager | Checks `/health`; if down, calls Runpod's start endpoint and polls | "Starting the GPU pod", then "Model server is ready" |
| 4 | Harness loop | The model picks tools, the harness runs them, the model decides the next step | The agent's checklist and a status line per step |
| 5 | Approval gate | Shell commands outside the checked read-only subset and all MCP calls pause the run; approvals are command-specific | Approve and Deny buttons, one request at a time |
| 6 | Harness | The model answers in plain text | The answer |
| 7 | Idle watchdog | No runs for the idle period: calls Runpod's stop endpoint | Nothing; the next request cold-starts |

Starting and stopping the GPU is ordinary code, not a model decision: the model runs on
that GPU, so it cannot decide its own start.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `LLM_BASE_URL` | `http://localhost:8000/v1` | OpenAI-compatible endpoint |
| `LLM_API_KEY` | `EMPTY` | Endpoint key |
| `LLM_MODEL` | `agent-model` | Served model name |
| `LLM_TEMPERATURE` | `0.2` | Sampling temperature; see the model's recipe |
| `LLM_EXTRA_BODY` | `{}` | Extra request fields sent on every call, as JSON (for example `top_p`) |
| `LLM_THINKING` | `{}` | Request fields for `off`, `on` and optionally `max` and `brief` |
| `LLM_THINKING_SCOPE` | `step` | `task` keeps medium thinking on throughout, using `brief` if present |
| `LLM_KEEP_REASONING` | `0` | `1` sends the model's reasoning back with each tool-call turn (Gemma 4, DeepSeek V4) |
| `LLM_CONTEXT_WINDOW` | `32768` | Match the server's `--max-model-len`; requests reserve reply and template space |
| `AGENT_WORKSPACE` | `workspace` | File-tool boundary and shell working directory; approved shell commands are not jailed |
| `AGENT_SKILLS` | `skills` | Folder of `<name>/SKILL.md` |
| `AGENT_TRACE` | `trace.jsonl` | One JSON line per model call and tool call; processes sharing the file take turns, so each line is written whole |
| `AGENT_CHECKPOINTS` | `checkpoints` | Saved state for `--resume` |
| `AGENT_TASKS` | `checkpoints/tasks` | Task records for cancel and resume; must be outside the workspace |
| `AGENT_MAX_STEPS` | `0` | Lowers the step cap for every effort level; `0` keeps each level's own cap |
| `AGENT_CONTEXT_BUDGET` | `24000` | Soft message-size estimate for compaction; the context-window preflight also includes schemas |
| `AGENT_MCP_CONFIG` | unset | Operator-controlled JSON file of approved servers and tool allowlists |
| `AGENT_DELIVERY_CONFIG` | unset | Operator-controlled JSON file of pre-approved checks, git dir, remote and base branch for `deliver.py` |
| `AGENT_MAX_SECONDS` | `900` | Shared agent-execution deadline; `0` disables it |
| `LLM_CALL_TIMEOUT` | `600` | Limit for one model call, in seconds (more than 0, at most 86400; checked when a run or the chat server starts); a call that reaches it raises `TimeoutError`, unless the run's own time limit came first, which stops the run at its time budget |
| `AGENT_MAX_TOTAL_TOKENS` | `100000` | Shared model-token allowance, including workers and summaries; `0` disables it |
| `AGENT_MAX_COST_USD` | `0` | Optional estimated model-token cost limit, not GPU rental |
| `LLM_INPUT_USD_PER_MILLION`, `LLM_OUTPUT_USD_PER_MILLION` | `0` | Endpoint token prices; both must be positive when a cost cap is set |
| `AGENT_AUTO_APPROVE` | `0` | `1` skips approvals; only for a throwaway sandbox |
| `RUNPOD_POD_ID`, `RUNPOD_API_KEY` | unset | Set both to let the pod manager start and stop the pod. A restricted key needs `pods:write`, and `pods:read` to look up the pod when Runpod refuses a start or stop |
| `RUNPOD_API` | `https://api.runpod.io/v2` | Runpod REST API base URL; v1 (`rest.runpod.io/v1`) was retired on 15 November 2026 |
| `LLM_HEALTH_URL` | the pod's proxy `/health` | Readiness check |
| `POD_IDLE_SECONDS` | `900` | Stop the pod after this much quiet |
| `POD_STOP_SETTLE_SECONDS` | `300` | After an accepted stop, how long a healthy reply is not taken as proof the pod is running again |
| `POD_START_TIMEOUT` | `1500` | Give up on a start after this many seconds |
| `APPROVAL_TIMEOUT` | `300` | An unanswered approval counts as a refusal |

## Runpod on-demand cost at a glance

Secure Cloud rates read on 27 November 2026. Month totals include a weights volume.

| Model | Pod | Per hour | Month at 176 h | Month always on |
|---|---|---|---|---|
| Gemma 4 26B-A4B | 1x A100 PCIe 80 GB | $2.09 | $378 | $1,536 |
| Gemma 4 26B-A4B | 1x H100 PCIe 80 GB | $2.89 | $519 | $2,120 |
| Gemma 4 31B | 1x H200 | $5.29 | $942 | $3,872 |
| Mistral Small 4 (FP8) | 2x H200 | $10.58 | $1,880 | $7,741 |
| DeepSeek V4-Flash (FP8) | 8x H200 | $42.32 | $7,476 | $30,922 |
| DeepSeek V4.1-Flash (FP8) | 4x H200 | $21.16 | $3,773 | $15,496 |
| DeepSeek V4.1-Flash (FP8) | 2x B200, one session at a time | $15.98 | $2,861 | $11,714 |

V4.1-Flash is the newer DeepSeek release. It rents for about half of V4-Flash's
eight-GPU recipe default, but it is the hardest of these to operate: a 511 GB checkpoint,
part of the model held in system memory, and a first load the recipe allows an hour for.

All thirteen configurations, the price table and the caveats are in
[`infra/runpod.md`](infra/runpod.md). Runpod changes prices often: edit `RATE` in
[`infra/costs.py`](infra/costs.py) and run it to recalculate.

### Disposable GPU validation

`infra/pod_test.sh` runs on the selected Linux GPU pod, not on your desktop. It supports
`gemma4`, `deepseek-v4` (one B300) and `deepseek-v41` (four H200), with `setup`, `serve`,
`smoke` and `evals` steps. It binds vLLM to localhost. See
[`infra/runpod.md`](infra/runpod.md) for settings, sharding, saved outputs and the
32K context used in the actual DeepSeek experiment. The script installs the then-current
vLLM; pin the tested image/model revision separately for reproducibility. It does not
stop the GPU or cap rental spending: export results and stop the pod yourself.

## Limits you should know about

- **Live coverage remains limited.** The graph-enabled B300 revalidation passed the
  scoped skill/worker/MCP workflow with strict independent review, plus four selected
  cases at low/medium. Failed eager baselines are preserved; this is not the full
  19-case benchmark. Run the smoke test and your own evals before deployment.
- **Most serving/thinking presets remain untested live.** Only the DeepSeek V4-Flash
  0731 configuration above had live protocol/thinking probes. Gemma, Mistral, V4.1,
  larger contexts and max-thinking configurations still need deployment-specific tests.
- **Higher effort costs more.** High and above think on every call and add at least one
  more model call per task; a review is a second agent run.
- **Workspace file writes are permitted without approval.** `write_file`, `edit_file`
  and plan updates may change files inside the workspace. MCP tools require approval.
  Automatic shell reads use checked literal workspace paths, a limited set of flags,
  and no shell expansion; other commands require approval. Recursive shell reads are
  not automatically approved because they can follow links outside the workspace.
- **Delivery checks and commits run without a click.** With a delivery config,
  `run_checks` runs the operator's pinned commands and `git_commit` commits locally, so
  pytest or npm executes code the model wrote on the harness host, as the same user as
  the harness. The environment allow-list and the git hardening are hygiene, not a
  boundary: keep that host disposable or run the checks under another user or in a
  container, scope the push token to one repository and export it only for
  `--push-only`, and never combine delivery with `AGENT_AUTO_APPROVE=1`.
- **The approval layer is not a sandbox.** Approved shell commands can access the host
  outside the workspace. Runpod pods cannot run nested containers, so put the agent on
  a separate disposable pod or VM that holds no credentials.
- **Chat requires operator-configured login**, but all runs still share one workspace.
  Ownership checks protect runs and approvals, not filesystem or credential isolation;
  use one trusted tenant and separate OS sandboxes before exposing it to untrusted users.
- **Cancel is not instant.** In-flight model calls, provider requests or pod starts can
  finish before the task stops. Checks and shell process trees stop at their next budget
  check. File edits and accepted provider writes remain; inspect them before resuming.
- **vLLM's API key does not protect every endpoint** (only `/v1`, `/v2` and `/inference`).
  For sensitive data, do not expose port 8000 through the public proxy.
- **Model cards overstate tool-calling reliability.** Choose a model from your own eval
  results. Section 4 of the document has the evidence.

## Rebuilding the document

```bash
npm install docx
bash docs/build/make.sh
```

The code listings in the document are cut from the source files by
`docs/build/excerpts.py`, so the document cannot drift from the code.

## Versions and third-party files

Tested with Python 3.13, openai 3.60.0, mcp 2.3.0, fastapi 0.165.0, uvicorn 0.54.0.
`app/static/` holds unmodified copies of htmx 2.0.10 and its SSE extension 2.2.4, both
under the Zero-Clause BSD licence; see
[`app/static/THIRD_PARTY.md`](app/static/THIRD_PARTY.md).

## License

Apache License 2.0; see [`LICENSE`](LICENSE). Third-party notices are in
[`NOTICE`](NOTICE) and, for the vendored htmx files, in
[`app/static/THIRD_PARTY.md`](app/static/THIRD_PARTY.md).
