# To do

claudeReasoning is a small, readable agent harness for open-weight models served by vLLM on Runpod
on-demand Pods, with a chat UI, on-demand GPU start and stop, and a design document. The aim is an
agent that does real work on real repositories, as close to a frontier coding agent as the model
allows, and numbers that show how close it gets. This list says what is left to do, in order.

Checked against main at bace827 on 22 December 2026, after #23 to #30 were merged.

## Step 1: Land the open pull requests

Merge them one at a time. Before each merge, update the branch from main, so that its CI runs on current main, and wait for it to pass. Both merge cleanly with main at bace827.

- #14 persists chat and coding tasks, with cancel, resume and restart recovery in chat and the terminal. Its branch is behind main; update it first.
- #9 adds a skills library with on-demand `find_skills` and license notices. It predates CI, so it has never had a CI run, and its branch is far behind main; update it from main first, which also starts CI.

## Step 2: Fix the known problems that are still open

No open pull request fixes these. "After #14" marks a problem in code that #14 adds or rewrites;
fix it once #14 has landed.

| Area | Problem | Where | Fix |
|---|---|---|---|
| Connectors | Closing keywords are checked only in `create_request` bodies and `commit_files` messages, not in titles or in GitHub `update_issue`, which can edit a pull request | `Connector.call` in `harness/integrations.py` | Check the titles and bodies of `create_request` and `update_issue` too |
| | A write sent near the deadline gets only the seconds left, and a write whose outcome is unknown is not recorded, so the stop message omits it; no approval prompt names earlier writes at all | `Connector.request`, `published_note()`, the approval prompts | Refuse a write when too little time is left, else give it the full 30 seconds; record unknown outcomes and name them in the stop message; name earlier writes to the same resource in later approval prompts |
| | GitHub `commit_files` writes every file as mode 100644, which clears executable bits and turns symlinks and submodules into files | `Connector.github` | Keep each path's mode from the base tree; refuse symlinks and submodules |
| | GitHub `commit_files` checks the head, then moves the branch with a fast-forward check only, so a force-push in between can be undone | `Connector.github` | Update the ref against the head it must still point to, or re-read it just before and document the window |
| | Writes rejected by an argument check, or stopped before any write is sent, as by `commit_files`' head check, still say "write outcome may be partial or unknown", and `expected_head` accepts 41 to 63 hex characters | `Connector.call` | Add that suffix only after a non-GET request; accept exactly 40 or 64 characters |
| Sandbox and checks | Cleanup signals the process group as the harness user and catches only `ProcessLookupError`, so under a prefix that runs commands as another user (the README's `sudo -u` example) or in a container, a command can outlive its timeout and a `PermissionError` can replace its result | `process_runner.run` | Let a small supervisor inside the prefix own and kill the group; catch `PermissionError` and report the command as possibly running |
| | A prefix that resets the environment, as `sudo` does by default, drops `PYTHONSAFEPATH`, `PYTHONUTF8` and each check's declared variables | `delivery_tools.check_env`, `run_check`, `run_shell` | Put `-P` or `-I` and `-X utf8` on check command lines, pass `PYTHONUTF8` and declared variables through the prefix, and say in the README what it must keep |
| | A prefix that finds commands on its own PATH looks up a check's bare program again, so the program that runs can differ from the one `_check` validated, or not exist. `sudo` does this through `secure_path`, set by default on Debian and Ubuntu, so the README's `sudo` prefix and `python -I -m unittest` check together are such a case | `delivery_tools._check`, `run_check` | Run the full path that `_check` validated |
| | Connectors accept any prefix that parses, so behind a pass-through prefix model-written checks can read their tokens | `integrations.load_config`, `sandbox_prefix()` | Probe the prefix at load and refuse one that can read the harness's environment; later, keep tokens in a separate process |
| | On Linux, a descendant that calls `setsid` leaves the process group and keeps running after cleanup | `process_runner.run` | Kill through a cgroup or a child subreaper; test a grandchild started with `setsid` |
| Workspace and file tools | On Windows the outside-the-workspace checks compare resolved path text, so `\\?\`, `\\?\UNC\` and `\\localhost\C$\` spellings of a workspace path pass as outside | `app/access.py`, `integrations.load_config`, `delivery_tools.outside_workspace` and `_check`, `code_cli`'s `--result` check, `task_store.TaskStore` (after #14) | One helper that compares file identity with `os.path.samefile` and refuses hard-linked configs |
| | `AGENT_MCP_CONFIG` is never checked to lie outside the workspace, as the delivery, connector and chat authentication configs are, though the README says only an operator-controlled configuration can launch servers. Kept in the workspace, it lets a run's file tools change the commands, arguments and passed-through variables of the stdio servers that the next harness CLI, `code_cli` or chat server start launches outside the sandbox prefix | `mcp_bridge.load_config` | Refuse a config inside the workspace, through the same helper |
| | `AGENT_CHECKPOINTS`, `AGENT_TRACE` and the `--result` files of the harness CLI and `deliver.py` are not checked to lie outside the workspace, as `code_cli`'s `--result` is. With checkpoints in the workspace, the file tools can rewrite what a resume loads, the evidence journal for the independent review included | `CHECKPOINT_DIR` and `TRACE_FILE` in `harness/mini_harness.py`, `--result` in its `__main__` and in `main()` in `harness/deliver.py` | Refuse such paths at startup, through the same helper |
| | `edit_file` cannot match text across a line end in a file that mixes LF and CRLF or has lone CRs | `edit_file` | Match on normalised line ends and map the match back to the stored text |
| | Git output and the agent case helpers still use the platform encoding | `delivery_tools.run_git`, `harness/checks/adr_lint.py`, `evals/agent_cases.py` | Pass `encoding="utf-8"` |
| CLI and chat server | The harness CLI reports a finished run as failed when printing its answer raises, as it does on Windows when stdout is a pipe and the answer holds a character outside the code page | `__main__` in `harness/mini_harness.py` | Print outside the `try`, with `errors="backslashreplace"`; check the other entry points that print model text |
| | The harness CLI loads `AGENT_MCP_CONFIG` before its `try`, so a malformed config or an MCP server that fails to start ends the process with a traceback and exit code 1, outside its documented 0, 2 and 3, and no `--result` is written | `__main__` in `harness/mini_harness.py` | Load the config inside the `try` |
| | A malformed numeric or JSON setting stops the entry points that read it with a traceback at import whose error does not name the setting, and some, such as `APPROVAL_TIMEOUT`, take negative or NaN values: at -5 the first approval of any tool but `run_shell` ends the run with a `ValueError` | settings at the top of `harness/mini_harness.py` and `harness/pod_manager.py`, `APPROVAL_TIMEOUT` in `harness/code_cli.py`, `harness/deliver.py` and `app/server.py`, and `POD_WATCH_SECONDS` in `app/server.py` | Read them through one helper that names the setting, refuses negative or NaN numbers, and exits 3, the code for a failed run |
| | `code_cli` exits 2, the code for stopped, on a usage error, and its early exits (connectors refused, no running pod, Ctrl-C, a client failure) return before `--result` is written, so an earlier run's file reads as this run's | `code_cli.main` | After #14, parse with `h.argument_parser()`, and write a failed `--result` on every early exit |
| | `code_cli` prints only the exception type when it fails, so a refused checks config shows no reason | `code_cli.main` | After #14, print the message too, clipped and printable |
| | When standard input is closed or cannot be read, `code_cli --interactive` waits forever | `Console._read` | Treat a missing or failing stream as end of input |
| | Without `AGENT_DELIVERY_CONFIG`, chat runs take no workspace lock, though the README says execution is serialized | `work()` in `app/server.py` | After #14, lock every run, or correct `README.md` |
| | The pod start ignores the run's time budget and, with a delivery config, holds the workspace lock while it waits | `work()` in `app/server.py`, `pod_manager.ensure_ready()` | After #14, start the pod before taking the lock, bounded by the run's time left |
| | Finished runs stay in `RUNS` for the life of the server | `app/server.py` | After #14, drop a finished run once its stream has closed and serve it from the task store |
| | Plain HTTP origins are allowed only for `localhost`, `127.0.0.1` and `::1`, and the sign-in cookie for those reaches every local port | `Access.configure` in `app/access.py` | Accept `http://<name>.localhost:<port>` and use one in the example config and the README |
| Delivery | `deliver.py` starts stages that run shell commands even with `AGENT_AUTO_APPROVE=1`, which the README says never to combine with delivery | `main()` in `harness/deliver.py` | Refuse to start a stage when it is set |
| | `deliver.py`, `code_cli.py` and the chat server refuse a config whose check names a bare `python` or `python3` that is not on PATH | `delivery_tools._check` | Map `python` and `python3` as `run_evals` does, or require full paths and say so in the README; test a check whose program is `python3` |
| Pod manager | A start sent while a stop settles can take the old container's `/health` as ready; a pod in ERROR logs a warning at every tick; `healthy()` leaves a 503's error unclosed | `ensure_ready()`, `stop_if_idle()`, `healthy()` | Accept `/health` only from a container started after the last stop; warn once; close the error |
| | The chat server's idle watchdog counts only its own runs, so it can stop the pod during a `code_cli`, `deliver.py`, harness CLI or `run_evals` run | `stop_if_idle()`, `touch()` | Share activity across processes, for example through a lease file |
| Checkpoints and traces | A checkpoint read can fail on Windows while another process replaces the file, and a run can delete the evidence journal that another run's newer checkpoint names | `load_checkpoint()`, `save_checkpoint()` | Retry the read; re-read the named journal just before deleting it, or lock per key |
| | `run_evals` reads the trace without the lock that `trace()` takes, and the README still asks for one trace path per process | `run_case()` in `harness/run_evals.py`, `README.md` | Take the lock while reading or skip an unfinished last line; update the README |
| | The harness CLI and `deliver.py` accept any `--run-id`, though it names the checkpoint, its evidence journal and the plan file: with `a/b` the first checkpoint save fails, and with `../escaped` the checkpoint is written outside `AGENT_CHECKPOINTS` | `__main__` in `harness/mini_harness.py`, `main()` in `harness/deliver.py` | Allow only 1 to 64 letters, digits, `_` and `-`, as `code_cli` does |
| Agent loop | The self-check keeps the draft only when the reply is the bare word `CONFIRMED`, so a reply of `CONFIRMED.` or `**CONFIRMED**`, or an empty one even after the retry without thinking, becomes the answer in place of the draft | `_run_agent` | Take a reply whose only word is CONFIRMED, with any punctuation or markup, as a confirmation; when the reply is empty, keep the draft or ask once more |
| Independent review | The review prompt says `list_evidence(offset=0)` where the brief names the offset to use | `REVIEWER_SYSTEM` | Use the brief's offset; rerun `tests/test_review_evidence.py` |
| | The review is capped at 40 steps, as every run but the main one is, and long records can reach that cap | `_run_agent` | Raise the cap at xhigh and max, give the review its own budget, or accept it; measure the choice |
| | When the harness sizes a reviewer turn's evidence pages, a think call's other arguments still count in full, `TURN_WORDS` (512) was set when whole words were counted, and `page_overhead()` prices every call as if its id had 64 characters, so pages can come out shorter than the room allows and a review can take more requests; shortening a turn to fit also recomputes `cut()` at every bound it tries | `_run_agent` and `quieter()`, `TURN_WORDS`, `page_overhead()`, `fit_exchange()`'s `cut()` and `cut_to_fit()` | Count other arguments as the thought is counted, retune `TURN_WORDS`, price the real call ids, cache cuts per bound |
| | Compaction during a review leaves room unused beside long pages, and never shows reasoning kept with calls | `compact()` | Give spare room to pages first; show kept reasoning when `LLM_KEEP_REASONING=1` |
| Evals | The shipped checks run `python -I` without `-X utf8`, so on Windows they keep the code page | `evals/delivery.coding.json`, `evals/delivery.evals.json`, `evals/coding_cases.py` and the `evals/tasks.coding.jsonl` it writes, the README example | Add `-X utf8` after `-I`, then regenerate `evals/tasks.coding.jsonl` |
| Tests | Five suites create temp folders at import and never remove them | `tests/test_app.py`, `test_delivery.py`, `test_evals.py`, `test_harness.py`, `test_ui_browser.py` | Remove them at exit |
| | The README names neither `TEST_SCRIPT_TIMEOUT` nor `PROCESS_RUNNER_TEST_SLACK` | `README.md` | Document both, and refresh the test totals after #14 and #9 |
| | The check that the composer does not hide the reply passes with a sticky composer too | `tests/test_ui_browser.py` | Use a reply taller than the viewport and scroll to its end |
| | The cancel test does not check that the child has exited, and nothing tests the call timer's socket shutdown over TLS or through a proxy | `tests/test_process_runner.py`, `tests/` | Check the exit as the output-limit test does; add a stalled local TLS server and a proxy case |
| | The scenario matrix that pull request descriptions cite is not in the repository | `tests/` | Add its runner and fixtures outside the default set of `tests/run_offline.py` |
| | The connectors run only against mocks | `tests/test_integrations.py`, `tests/mock_integrations.py` | Add an opt-in script for disposable GitHub, GitLab and Jira projects, and record its results |
| Docs | The design document has not changed since 27 November; its source still gives the v1 stop URL and says summaries hold only tool calls and results | `docs/build/build_doc.js` | Bring it up to date with main and rebuild the `.docx` |
| | The README names neither `POD_POLL_SECONDS` (default 10) nor `POD_WATCH_SECONDS` (default 60), though its settings table lists the other pod settings | `README.md` | Add both to the settings table |
| | The README's "Versions and third-party files" section says the code was tested with Python 3.13, and `requirements.txt` says the tests ran with 3.11 and 3.13, but CI runs 3.11 and 3.14 | `README.md`, `requirements.txt` | Name the versions CI runs, and update them when step 6 adds 3.12 and 3.13 |

## Step 3: Let the agent work on a real repository

Perception:
- Page `read_file` by line: required `offset` and `limit`, numbered lines, and the file's line count at the end. Today it returns the whole file, clipped to 6,000 characters by cutting its middle.
- Add `find_files(glob)` and `search_files(pattern, glob)`, jailed to the workspace and capped, and give them to every run, the independent review included. Today `list_dir` lists one level, read-only `grep` cannot recurse, and coding tasks have no `run_shell`.
- When a result is clipped, save the whole output under `.agent/out/` and name the file in the result. `git_commit` already leaves `.agent/` out, and the gate's clean-tree check ignores it.
- Add the target's size and modification time to the repeat guard's key for `read_file` and `list_dir`, so a third read after an edit runs.
- Say in `read_file`'s result when a file is not valid UTF-8, and let `edit_file` keep the bytes it cannot decode, or refuse `write_file` over such a file. Today `read_file` shows those bytes as U+FFFD and `edit_file` fails with a `UnicodeDecodeError`, which leaves `write_file`: a file rewritten from what `read_file` showed has U+FFFD in place of the original bytes.
- Add an agent eval case on a tree of about 30 files that needs a definition and its uses found (`evals/agent_cases.py`). The largest case today has 4 files.
- Add an environment block to every system prompt, workers and coding tasks included: date, OS, the shell `run_shell` uses, where it is granted, the workspace root and, with a git block, the branch.

Gate loop:
- On a gate rejection, resume the same level with the gate's report as a user message, and climb only once a set number of corrections is spent (`run_escalating`). Today the next level starts without the transcript and reads `.agent/gate-report.md`.
- Keep the plan when a rejected answer climbs a level; today a run that does not resume deletes it.
- Give the build, pipeline and quality stages read-only `git_status` and `git_diff` through `run_git()`. Today the model sees git state only in `git_commit`'s output and the gate report.
- Give coding tasks one correction round in the same transcript when `coding.run`'s rerun of the required checks or its final review fails. Today either rejects the task; only the reviews inside the agent's own run, at xhigh and max, get correction rounds.

Run robustness:
- Retry model calls on connection errors, timeouts and 5xx answers within the run's time and token budget (`call_model()`, which sets `max_retries=0`).
- Keep `finish_reason`, and tell the model when a reply was cut at its token limit instead of taking it as complete.
- Replace lone surrogates in replies, and in tool arguments once parsed, before `execute()` hashes or runs them. Today a raw one in a call's arguments ends the run, and one escaped as `\ud800` reaches `write_file` and `update_plan`, which empty the file they target before failing; have both encode the text before they open the file.
- Add `append_file` for files longer than one reply; `deliver.py` asks for files under about 150 lines instead.
- Warn the model two steps before the step limit.
- Resume a delivery stage once from its checkpoint after a crash. `deliver.py` has no `--resume` today, so running it again starts the agent over; only the ladder's next level resumes a stopped one, within the same process.

Done when: each item has offline tests, the 30-file case's grader passes its reference solution, and in a coding task and a build stage the model can find, page, edit and recheck code with no clipped read, refused re-read or lost plan, while one transient model error no longer ends the stage, and a gate rejection is corrected at the same level before the ladder climbs.

## Step 4: Measure before changing more

- Make `infra/pod_test.sh` reproduce the tested configuration in `infra/runpod.md`: pin vLLM and the model revision, add that preset, and add `REPEATS`, `--delivery` for the agent set and a coding step. Today it installs the current vLLM and runs one repeat.
- Commit, under `infra/`, the scripts behind the live probes, checks and workflows that `infra/runpod.md` reports, then run them, `harness/smoke_test.py`, one `code_cli` task and one delivery stage on current main. The only live runs on record (27 November 2026) used a snapshot older than main.
- Build fixture repositories of 10 to 30 files with commit history, visible and hidden tests, a reference fix and near misses, validated offline as `tests/test_coding_cases.py` does. Today only the coding set and the agent case `make-tests-pass` pair visible tests with hidden checks, and no case has history.
- Run a delivery build stage against a local bare remote as an eval case, graded by its gate items and hidden tests. `tests/test_delivery.py` already runs a build stage against a local bare remote with the mock model.
- Give each repeat its own run id, and keep its messages, trace records and final files outside the eval workspace. Today repeats share one id per case and level, and `run_case()` empties the workspace.
- Report each case's passes out of its repeats, an interval on each level's pass rate, and the cases that changed between levels.
- Record `--delivery` in every eval report: hash the config and list the tools the agent was given, with or without `--coding`. Today `metadata()` in `harness/run_evals.py` reads the config only with `--coding`, so a report on the agent set shows no delivery config and does not say that `run_checks` was offered.
- Commit one live baseline in a dated folder: `evals/tasks.agent.jsonl` at low, medium and high with `--delivery evals/delivery.evals.json`, and `evals/tasks.coding.jsonl` with `--coding --delivery evals/delivery.coding.json` at high, three repeats each, with the model revision and serve settings. Then run the same benchmark for each served model, and validate the other presets in `infra/runpod.md` live.

Done when: a dated report for both task files on a pinned configuration is in the repository, the README cites it, and each later change is compared with it.

## Step 5: Cheap quality gains, each checked against step 4

- Same-level attempts: add `deliver.py --attempts N`, which, once step 3's same-level corrections are spent, retries the stage at the same level from where it began (its start commit, or for a stage without one, a copy of its files taken at the start) and keeps the first attempt the gate accepts. Add pass@N to `run_evals`.
- Evidence for the independent review: the diff since the start and the latest required-check results, as records it can page. Coding tasks already pass it the rerun checks; delivery stages run it only at xhigh and max, above `deliver.py`'s default `--stop high`.
- Evidence for the gate: reject deleted test files and new skip markers, in `Gate` since the stage's start commit, and in `coding.run`, which makes no commits, since a snapshot of the workspace's test files taken when the task starts.
- Ask once more when the self-check gets a bare CONFIRMED with no tool call after the prompt.
- A model per role: an operator file that gives the main run, workers, the independent review and summaries their own endpoint and settings. Then let escalation climb (effort, model) pairs.

Done when: each change stays only if the step 4 benchmark shows more accepted cases at equal or lower cost, with its report committed next to the baseline.

## Step 6: The product around the loop

Permissions and execution:
- An operator rules file outside the workspace that allows, denies or asks by tool and argument pattern, with presets. Today approval is fixed in code, by each tool's `needs_approval` and `operator_only` flags (the second for connector writes) and by `run_shell`'s list of read-only commands, and `AGENT_AUTO_APPROVE=1` approves every tool but connector writes.
- "Approve for this run" in chat, `code_cli` and `deliver.py`, never for connector writes or pushes.
- An `ask_user` tool, so the model can ask a question and carry on; unattended runs get a refusal.
- A built-in container sandbox for checks and shell commands where Docker is present and `AGENT_SANDBOX_COMMAND` is unset. Runpod pods cannot run nested containers, so this needs a harness host that is not one.
- Background jobs with log files, for dev servers and long test runs, and an operator setting for the 120-second shell limit.

Conversations, beyond #14:
- Group #14's task records into conversations, and show whole conversations with their step logs after a reload.
- Let a follow-up message continue the same conversation, in chat and in `code_cli --interactive`.
- Queue messages sent while a run works, and add them before the next model call.
- Show tool calls with their arguments, results and file diffs in the chat, and stream the model's text as it is written.

Prompt:
- Pin a project instructions file from the workspace root into the system prompt, read once per run and ranked below the harness rules.
- Send the plan and the summary after the turns, so the first two messages stay the same from step to step.
- Use a fixed compaction template, with the files changed taken from the run's own tool calls.

Cost and the pod:
- Record GPU seconds and dollars per run from an operator's hourly rate, beside tokens, in the trace, the `--result` files and eval reports.
- A daily GPU spend cap across processes: refuse starts and stop the pod once it is reached.
- `--start-pod` and `--stop-pod` on every entry point, and `python harness/pod_manager.py status|start|stop`. Today only the chat server starts and stops the pod.
- A tested private route to the model server, on which only `/health` answers without the key.

Operations:
- `pyproject.toml` with console commands, a container image for the harness host, `harness/doctor.py` to check the whole setup, operator hooks around tool calls, `--output stream-json`, and a lint job in CI, then macOS and Python 3.12 and 3.13.

Done when: an operator can install the harness, check the setup, set permissions and a spend cap, and run chat, the CLI and delivery against one pod, with each feature tested and in the README.

## Not on this list: limits the model sets

The harness can raise the floor on these, not the ceiling.

- Usable context: paging, clipping and summaries keep a run inside the window; how well the model uses what is there is its own.
- Long-horizon habits: a plan, checkpoints and the gate keep a long task on track; holding a goal over many steps is the model's.
- Tool-call reliability: schemas and error answers catch bad calls; making fewer of them is the model's.
- Reply length: `append_file` and paged reads (step 3) will split large work; how much the model writes well in one reply is its own.
- Honest self-checking: checks, the gate and the independent review catch some false claims of success; not making them is the model's.
