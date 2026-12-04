"""server.py - HTMX chat UI in front of the harness, with on-demand GPU start.

Run from the repository root:
    uvicorn server:app --app-dir app --host 127.0.0.1 --port 8080
Set AGENT_CHAT_AUTH_CONFIG to an operator-owned single-tenant access configuration.
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from access import Access, Principal
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "harness"))

import mini_harness as h  # noqa: E402
import pod_manager  # noqa: E402
import coding  # noqa: E402
import delivery_tools  # noqa: E402
import integrations  # noqa: E402
import task_store  # noqa: E402

INTEGRATIONS_CONFIG = os.environ.get("AGENT_INTEGRATIONS_CONFIG", "")
CODING_CONFIG = os.environ.get("AGENT_DELIVERY_CONFIG", "")
WORKSPACE_LOCK = threading.Lock()
ACCESS = Access()
EXTRA_TOOLS: list[str] = []

APPROVAL_TIMEOUT = float(os.environ.get("APPROVAL_TIMEOUT", "300"))   # seconds
EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high",
                 "max": "Max"}
Level = Literal["low", "medium", "high", "xhigh", "max"]

TOOLS = list(h.ORCHESTRATOR_TOOLS)
TASKS = task_store.from_env(h.WORKSPACE, h.CHECKPOINT_DIR)
CANCELLED = "Cancelled at your request. Resume continues from the last saved step."
HISTORY = 10


def text(value) -> str:
    """Model- or provider-derived text as HTML: escaped, with control characters removed."""
    return html.escape(h.printable(str(value)))


def sse(event: str, fragment: str) -> str:
    # EventSource ends a line at CR, LF or CRLF, so every one of them must start a new data: line
    return f"event: {event}\n" + "".join(f"data: {line}\n" for line in re.split(r"\r\n|\r|\n", fragment)) + "\n"

@asynccontextmanager
async def lifespan(app: FastAPI):
    h.check_call_timeout(h.CALL_TIMEOUT)          # refuse to start rather than start a pod per request
    try:
        TASKS.recover("server")
        ACCESS.configure(os.environ.get("AGENT_CHAT_AUTH_CONFIG", ""), h.WORKSPACE)
        if CODING_CONFIG:
            coding.configure(CODING_CONFIG)
        if h.MCP_CONFIG:
            import mcp_bridge
            EXTRA_TOOLS.extend(mcp_bridge.load_config(h.MCP_CONFIG))
        if INTEGRATIONS_CONFIG:
            EXTRA_TOOLS.extend(integrations.load_config(INTEGRATIONS_CONFIG))
        TOOLS.extend(EXTRA_TOOLS)
        yield
    finally:
        ACCESS.close()
        if h.MCP_CONFIG:
            import mcp_bridge
            mcp_bridge.close()
        if INTEGRATIONS_CONFIG:
            integrations.close()
        EXTRA_TOOLS.clear()
        TOOLS[:] = h.ORCHESTRATOR_TOOLS
        if CODING_CONFIG:
            delivery_tools.close()


app = FastAPI(title="Agent chat", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
RUNS: dict[str, "Run"] = {}


@app.middleware("http")
async def authorize(request: Request, call_next):
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin"}
    origin = f"{request.url.scheme}://{request.url.netloc}"
    if not ACCESS.origin:
        return JSONResponse({"detail": "Chat authentication is unavailable"}, status_code=503, headers=headers)
    if origin != ACCESS.origin:
        return JSONResponse({"detail": "Invalid chat origin"}, status_code=400, headers=headers)
    public = request.url.path == "/login" or request.url.path.startswith("/static/")
    credentials = ACCESS.authenticate(request.headers.get("authorization"), request.cookies.get(ACCESS.cookie))
    if not public and credentials is None:
        if request.url.path == "/" and request.method == "GET" and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/login", status_code=303, headers=headers)
        return JSONResponse({"detail": "Authentication required"}, status_code=401,
                            headers={**headers, "WWW-Authenticate": "Bearer"})
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if (request.url.path == "/login" or credentials is None or credentials[2]) and request.headers.get("origin") != ACCESS.origin:
            return JSONResponse({"detail": "Same-origin browser request required"}, status_code=403, headers=headers)
    request.state.credentials = credentials
    response = await call_next(request)
    response.headers.update(headers)
    return response


LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Sign in</title>
<style>body { font: 16px/1.5 system-ui; max-width: 420px; margin: 60px auto; padding: 20px; }
input, button { box-sizing: border-box; width: 100%; padding: 12px; margin: 8px 0; }
button { background: #1f3a5f; color: white; border: 0; border-radius: 8px; }</style></head>
<body><h1>Sign in to Agent chat</h1><p>Use the access token supplied by the operator.</p>
<form method="post" action="/login"><label for="access-token">Access token</label>
<input id="access-token" name="token" type="password" autocomplete="off" required autofocus>
<button>Sign in</button></form></body></html>"""


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return LOGIN


@app.post("/login")
def login(token: str = Form("")):
    session = ACCESS.login(token)
    if session is None:
        return HTMLResponse(LOGIN.replace("<form", '<p role="alert">Invalid access token.</p><form'), status_code=401)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(ACCESS.cookie, session, max_age=ACCESS.session_seconds, httponly=True,
                        secure=ACCESS.origin.startswith("https://"), samesite="strict", path="/")
    return response


@app.post("/logout")
def logout(request: Request):
    ACCESS.logout(request.cookies.get(ACCESS.cookie))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(ACCESS.cookie, httponly=True, secure=ACCESS.origin.startswith("https://"), samesite="strict")
    return response


class Run:
    """One user request: its event log and at most one pending approval."""

    def __init__(self, owner: Principal, run_id: str = "") -> None:
        self.owner = owner
        self.id = run_id or uuid.uuid4().hex[:12]
        self.cancel_requested = threading.Event()
        self.budget: h.RunBudget | None = None
        self.events: list[tuple[str, str]] = []      # (event name, HTML fragment)
        self.changed = threading.Condition()
        self.finished = False
        self.decision = False
        self.answered = threading.Event()
        self.approval_lock = threading.Lock()
        self.pending_approval: str | None = None
        self.approval_deadline = 0.0

    def emit(self, event: str, fragment: str, last: bool = False) -> None:
        with self.changed:
            self.events.append((event, fragment))
            self.finished = self.finished or last
            self.changed.notify_all()

    def ask(self, name: str, args: dict) -> bool:
        command = args.get("command")
        if h.CONTROL.search(name) or (isinstance(command, str) and h.CONTROL.search(command)):
            self.emit("status", f"Refused approval for {text(name)}: the request contains control characters")
            return False
        if not self.approval_lock.acquire(timeout=h.time_left(APPROVAL_TIMEOUT)):
            h.time_left(APPROVAL_TIMEOUT)
            return False
        try:
            approval_id = uuid.uuid4().hex
            wait_seconds = h.time_left(APPROVAL_TIMEOUT)
            with self.changed:
                self.answered.clear()
                self.decision = False
                self.pending_approval = approval_id
                self.approval_deadline = time.monotonic() + wait_seconds
            buttons = "".join(
                f'<button hx-post="/runs/{self.id}/approval/{approval_id}/{choice}" '
                f'hx-target="closest .approval-request" hx-swap="innerHTML">{label}</button>'
                for choice, label in (("allow", "Approve"), ("deny", "Deny")))
            detail = html.escape(command if isinstance(command, str) else json.dumps(args, ensure_ascii=True))
            tool = html.escape(name)
            self.emit("approval", f'<div class="approval-request" id="approval-{approval_id}">'
                                  f"<p>The agent wants to use <code>{tool}</code>:"
                                  f'<br><code class="detail">{detail}</code></p>{buttons}</div>')
            while True:
                answered = self.answered.wait(h.time_left(
                    max(0, self.approval_deadline - time.monotonic())))
                h.time_left(APPROVAL_TIMEOUT)
                if answered or time.monotonic() >= self.approval_deadline:
                    with self.changed:
                        return answered and self.decision
        finally:
            with self.changed:
                self.pending_approval = None
            self.emit("approval", "<span></span>")
            self.approval_lock.release()

    def cancel(self) -> None:
        """Stop at the next budget check and invalidate the pending approval."""
        with self.changed:
            self.cancel_requested.set()
            budget = self.budget
        if budget is not None:
            with budget.lock:
                budget.stopped = budget.stopped or "cancellation request"
        # Wake the approval only after the stop is visible, so it is not recorded as a denial.
        with self.changed:
            if self.pending_approval:
                self.decision = False
                self.pending_approval = None
                self.answered.set()


def rendered_outcome(status: str, checks: list[dict]) -> str:
    return f"<strong>{status.capitalize()}</strong>" + "".join(
        f"<br>{text(row['name'])}: {'passed' if row['exit'] == 0 else 'did not pass'} "
        f"(exit={int(row['exit']) if row['exit'] is not None else 'none'}, {float(row['seconds'])}s)"
        for row in checks)


def control(run_id: str, status: str) -> str:
    if status in task_store.ACTIVE:
        return (f'<span class="cancel-request"><button hx-post="/runs/{run_id}/cancel" '
                'hx-target="closest .cancel-request" hx-swap="innerHTML">Cancel</button></span>')
    if status in task_store.RESUMABLE:
        return (f'<button hx-post="/runs/{run_id}/resume" hx-target="#messages" '
                'hx-swap="beforeend" hx-on::after-request="if(event.detail.successful) '
                'this.closest(\'.control\').replaceChildren()">Resume</button>')
    return ""


def current_run() -> Run | None:
    return RUNS.get(h.RUN_ID.get())


def on_trace(record: dict) -> None:
    """Turn harness trace events into status lines for the run they belong to."""
    run = RUNS.get(record["run"])
    if run is None:
        return
    if record["event"] == "model" and record["tool_calls"]:
        who = {"worker": "Worker", "reviewer": "Reviewer"}.get(record["agent"], "Agent")
        tools = text(", ".join(record["tool_calls"]))
        run.emit("status", f"{who} step {record['step']}: {tools}")
    elif record["event"] == "review":
        verdict = "passed" if record["passed"] else "changes requested"
        run.emit("status", f"Independent review: {verdict}")
    elif record["event"] == "plan":
        run.emit("plan", text(record["plan"]).replace("\n", "<br>"))
    elif record["event"] == "compact":
        run.emit("status", "Summarising earlier steps to free context")
    elif record["event"] == "worker_start":
        run.emit("status", f"Delegating to worker: {text(', '.join(record['tools']))}")
    elif record["event"] == "budget_limit":
        run.emit("status", f"Execution stopped: {text(record['reason'])}")
    elif record["event"] == "coding_stage":
        run.emit("status", f"Coding: {text(record['stage'])}")
    elif record["event"] == "check":
        outcome = "passed" if record["exit"] == 0 else "did not pass"
        run.emit("status", f"Check {text(record['name'])}: {outcome}")
    elif record["event"] == "coding_review":
        run.emit("status", "Coding review: " + ("passed" if record["passed"] else "rejected"))


h.LISTENERS.append(on_trace)
h.ask_operator = lambda name, args: bool(current_run() and current_run().ask(name, args))


def work(run: Run, message: str, effort: str, mode: str = "chat", resume: bool = False) -> None:
    h.RUN_ID.set(run.id)
    locked = False
    budget_token = budget = None
    status, answer, checks, review = "failed", "", [], ""
    try:
        crashed = False
        try:
            budget = h.RunBudget(h.EFFORTS[effort])
            with run.changed:
                run.budget = budget
                if run.cancel_requested.is_set():
                    budget.stopped = "cancellation request"
            budget_token = h.BUDGET.set(budget)
            if CODING_CONFIG:
                locked = WORKSPACE_LOCK.acquire(blocking=False)
                if not locked:
                    run.emit("status", "Waiting for the shared workspace")
                    deadline = time.monotonic() + h.time_left(h.RUN_MAX_SECONDS or 900)
                    while not locked:
                        wait = min(0.2, deadline - time.monotonic())
                        if wait <= 0:
                            raise h.BudgetExceeded("workspace wait budget")
                        h.time_left(wait)          # a cancellation stops the wait too
                        locked = WORKSPACE_LOCK.acquire(timeout=wait)
            budget.remaining()
            TASKS.update(run.id, status="running")
            pod_manager.ensure_ready(lambda note: run.emit("status", text(note)))
            run.emit("status", f"Working at {EFFORT_LABELS[effort].lower()} effort")
            if mode == "coding":
                result = coding.run(message, effort=effort, resume=resume, extra_tools=tuple(EXTRA_TOOLS))
                status, answer, checks, review = result.status, result.answer, result.checks, result.review
            else:
                answer = h.run_agent(message, h.orchestrator_system(), TOOLS, effort=effort, resume=resume)
                status = "stopped" if h.stopped(answer) else "finished"
        except h.BudgetExceeded as err:
            status, answer = "stopped", f"Stopped at the {err}.{h.published_note()}"
        except Exception as err:
            detail = type(err).__name__ if mode == "coding" else f"{type(err).__name__}: {err}"
            status, answer, crashed = "failed", f"Run failed. {detail}", True
        if status == "stopped" and run.cancel_requested.is_set():
            status, answer = "cancelled", CANCELLED + h.published_note()
        # outcome and checks come only from the executor's structured result, never from model text
        if mode == "coding" or status == "cancelled":
            run.emit("outcome", rendered_outcome(status, checks))
        if crashed:
            run.emit("answer", f'<span class="error">{text(answer)}</span>')
        else:
            shown = answer + (f"\n\nIndependent review:\n{h.clip(review, 2000)}" if review else "")
            run.emit("answer", text(shown).replace("\n", "<br>"))
    finally:
        if locked:
            WORKSPACE_LOCK.release()
        if budget_token is not None:
            h.BUDGET.reset(budget_token)
        pod_manager.touch()
        try:
            TASKS.update(run.id, status=status, answer=answer, checks=checks, review=review,
                         tokens=budget.tokens if budget else 0)
        finally:
            run.emit("status", "<span></span>")
            run.emit("approval", "<span></span>")
            run.emit("control", control(run.id, status))
            run.emit("done", "ok", last=True)


def active_runs() -> int:
    return sum(not run.finished for run in RUNS.values())


if pod_manager.POD_ID:
    pod_manager.start_watchdog(active_runs,
                               every=float(os.environ.get("POD_WATCH_SECONDS", "60")))

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent chat</title>
<script src="/static/htmx.min.js"></script>
<script src="/static/sse.min.js"></script>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; margin: 0; background: #f5f6f8; color: #1c2733; }
  main { max-width: 760px; margin: 0 auto; padding: 16px; }
  h1 { font-size: 20px; }
  .msg { padding: 10px 14px; border-radius: 10px; margin: 10px 0; overflow-wrap: anywhere; }
  .user { background: #1f3a5f; color: #fff; margin-left: 15%; }
  .agent { background: #fff; border: 1px solid #d5dbe3; margin-right: 15%; }
  .status { color: #5b6573; font-size: 14px; }
  .plan:not(:empty) { font-size: 14px; border-left: 3px solid #c3cad4; padding-left: 10px;
                      margin-bottom: 8px; }
  .approval:not(:empty) { margin-top: 6px; }
  .approval button { margin-right: 8px; padding: 6px 14px; }
  .approval .detail { white-space: pre-wrap; }
  .outcome:not(:empty) { margin-bottom: 8px; }
  .control:not(:empty) { margin-top: 6px; font-size: 14px; color: #5b6573; }
  .control button { padding: 6px 14px; font-size: 14px; background: #5b6573; }
  .error { color: #a12626; }
  .session { padding: 0; justify-content: space-between; }
  .mode { display: flex; gap: 16px; }
  .mode input { flex: none; }
  form { display: flex; flex-wrap: wrap; gap: 8px; padding: 12px 0; background: #f5f6f8; }
  input { flex: 1; min-width: 0; padding: 10px; font-size: 16px; border: 1px solid #c3cad4;
          border-radius: 8px; }
  select { padding: 10px 4px; font-size: 16px; border: 1px solid #c3cad4;
           border-radius: 8px; background: #fff; color: inherit; }
  button { padding: 10px 16px; font-size: 16px; border: 0; border-radius: 8px;
           background: #1f3a5f; color: #fff; }
</style></head>
<body hx-ext="sse"><main>
<h1>Agent chat</h1>
<form class="session" method="post" action="/logout"><span>__IDENTITY__</span><button>Sign out</button></form>
<div id="messages"></div>
<form hx-post="/chat" hx-target="#messages" hx-swap="beforeend"
      hx-on::after-request="if(event.detail.successful) this.elements.message.value = ''">
  <div class="mode" style="flex-basis: 100%">__MODE__</div>
  <input name="message" aria-label="Task" placeholder="Give the agent a task" required autofocus>
  <select name="effort" aria-label="Effort">__EFFORTS__</select>
  <button>Send</button>
</form>
</main></body></html>""".replace("__EFFORTS__", "".join(
    f'<option value="{value}"{" selected" if value == "medium" else ""}>{label}</option>'
    for value, label in EFFORT_LABELS.items()))


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> str:
    principal = request.state.credentials[0]
    modes = (f'<label><input type="radio" name="mode" value="coding" '
             f'{"checked" if CODING_CONFIG else "disabled"}> Coding</label>'
             f'<label><input type="radio" name="mode" value="chat" '
             f'{"" if CODING_CONFIG else "checked"}> General</label>')
    page = PAGE.replace("__MODE__", modes).replace("__IDENTITY__", html.escape(f"{principal.user} / {principal.tenant}"))
    if CODING_CONFIG:
        page = page.replace('value="medium" selected', 'value="medium"').replace(
            'value="high"', 'value="high" selected')
    history = []
    for record in sorted(TASKS.list(owner_of(principal), "server", limit=HISTORY), key=lambda row: row["created"]):
        run = RUNS.get(record["id"])
        if record["status"] in task_store.ACTIVE and run is not None and not run.finished:
            history.append(bubbles(record["id"], record["task"], record["status"]))
        else:
            result = (rendered_outcome(record["status"], record["checks"])
                      if record["mode"] == "coding" or record["status"] == "cancelled" else "")
            shown = record["answer"]
            if record["review"]:
                shown += "\n\nIndependent review:\n" + h.clip(record["review"], 2000)
            history.append(f'<div class="msg user">{html.escape(record["task"])}</div>'
                           f'<div class="msg agent"><div class="status">{html.escape(record["status"].capitalize())}'
                           f' &middot; attempt {record["attempts"]}</div>'
                           f'<div class="outcome">{result}</div>'
                           f'<div class="answer">{text(shown).replace(chr(10), "<br>")}</div>'
                           f'<div class="control">{control(record["id"], record["status"])}</div></div>')
    return page.replace('<div id="messages"></div>', f'<div id="messages">{"".join(history)}</div>')


def owner_of(principal: Principal) -> dict:
    return {"tenant": principal.tenant, "user": principal.user}


def bubbles(run_id: str, message: str, status: str = "queued") -> str:
    return (f'<div class="msg user">{html.escape(message)}</div>'
            f'<div class="msg agent" sse-connect="/runs/{run_id}/events" sse-close="done">'
            '<div class="plan" sse-swap="plan"></div>'
            f'<div class="status" sse-swap="status">{status.capitalize()}</div>'
            '<div class="approval" sse-swap="approval"></div>'
            '<div class="outcome" sse-swap="outcome"></div>'
            '<div class="answer" sse-swap="answer"></div>'
            f'<div class="control" sse-swap="control">{control(run_id, status)}</div></div>')


def start(run: Run, message: str, effort: str, mode: str, resume: bool = False) -> None:
    RUNS[run.id] = run
    threading.Thread(target=work, args=(run, message, effort, mode, resume), daemon=True).start()


@app.post("/chat", response_class=HTMLResponse)
def chat(request: Request, message: str = Form(...), effort: Level = Form("medium"),
         mode: Literal["chat", "coding"] = Form("chat")) -> str:
    if not message.strip():
        raise HTTPException(422, "A task is required")
    if mode == "coding" and not CODING_CONFIG:
        raise HTTPException(503, "Coding requires operator-configured checks")
    run = Run(request.state.credentials[0])
    TASKS.create(run.id, owner_of(run.owner), "server", mode, effort, message)
    start(run, message, effort, mode)
    return bubbles(run.id, message)


def owned_record(request: Request, run_id: str) -> dict:
    try:
        record = TASKS.get(run_id)
    except task_store.TaskError:
        record = None
    if (record is None or record["runner"] != "server"
            or record["owner"] != owner_of(request.state.credentials[0])):
        raise HTTPException(404, "unknown run")
    return record


@app.post("/runs/{run_id}/cancel", response_class=HTMLResponse)
def cancel(request: Request, run_id: str) -> str:
    owned_record(request, run_id)
    run = RUNS.get(run_id)
    if run is None or run.finished:
        raise HTTPException(409, "the task is not running")
    run.cancel()
    TASKS.update(run_id, cancel_requested=True)
    return "Cancelling after the current step"


@app.post("/runs/{run_id}/resume", response_class=HTMLResponse)
def resume(request: Request, run_id: str) -> str:
    record = owned_record(request, run_id)
    if record["mode"] == "coding" and not CODING_CONFIG:
        raise HTTPException(503, "Coding requires operator-configured checks")
    try:
        record = TASKS.claim_resume(run_id)
    except task_store.TaskError as err:
        raise HTTPException(409, str(err)) from None
    run = Run(request.state.credentials[0], run_id)
    start(run, record["task"], record["effort"], record["mode"], resume=True)
    return bubbles(run_id, f"Resume (attempt {record['attempts']}): {record['task']}")


def owned_run(request: Request, run_id: str) -> Run:
    run = RUNS.get(run_id)
    if run is None or run.owner != request.state.credentials[0]:
        raise HTTPException(404, "unknown run")
    return run


@app.get("/runs/{run_id}/events")
def events(request: Request, run_id: str) -> StreamingResponse:
    """Server-sent events for one run. A reconnecting browser gets the log replayed."""
    run = owned_run(request, run_id)
    principal, key, browser = request.state.credentials

    def stream():
        sent = 0
        while True:
            with run.changed:
                if len(run.events) == sent and not run.finished:
                    run.changed.wait(timeout=15)
                batch, finished = run.events[sent:], run.finished
            if ACCESS.principal(key, browser) != principal:
                yield 'event: answer\ndata: Session expired. <a href="/login">Sign in again</a>\n\nevent: done\ndata: ok\n\n'
                return
            if not batch and not finished:
                yield ": keep-alive\n\n"          # keeps idle proxies from closing us
                continue
            for event, fragment in batch:
                yield sse(event, fragment)
            sent += len(batch)
            if finished and sent == len(run.events):
                return

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


@app.post("/runs/{run_id}/approval/{approval_id}/{choice}", response_class=HTMLResponse)
def approval(request: Request, run_id: str, approval_id: str, choice: Literal["allow", "deny"]) -> str:
    run = owned_run(request, run_id)
    with run.changed:
        if (run.pending_approval != approval_id
                or time.monotonic() >= run.approval_deadline):
            raise HTTPException(409, "approval is no longer pending")
        run.decision = choice == "allow"
        run.pending_approval = None
        run.answered.set()
        return "Approved" if run.decision else "Denied"
