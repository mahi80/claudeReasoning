"""Mock of the two things pod_manager talks to: Runpod's REST API v2 for one pod, and /health.

POST /v2/pods/pod123/action takes {"action": "start"} or {"action": "stop"} sent as JSON. A
start may also carry a "stopAt" string, as v2's PodActionRequest allows; the mock ignores it.
It answers 422 to any other body. Like Runpod, it answers 409 to an action the pod's status
does not allow (a start while it runs, a stop once it has exited), and GET /v2/pods/pod123
returns the pod's status with the actions it allows. The retired v1 paths answer 404. After
a start the 'pod' needs a few health polls before it reports healthy, which stands in for
container start and model loading. Set "limited" to refuse starts as Runpod does past the
account's GPU limits. Set "read_reply" to an (HTTP status, body) pair that GET
/v2/pods/pod123 should answer instead, to "drop" to close the connection without a reply,
or to "cut" to send a reply shorter than its Content-Length.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"running": False, "polls_left": 0, "starts": 0, "stops": 0, "bad_auth": 0,
         "warm_polls": 3, "conflicts": 0, "bad_requests": 0, "limited": False,
         "read_reply": None, "calls": []}
LOCK = threading.Lock()
POD = "/v2/pods/pod123"
ACTIONS = {"RUNNING": ["stop", "restart", "terminate"], "EXITED": ["start", "terminate"]}


def pod() -> dict:
    """The pod as v2 returns it, trimmed to the fields pod_manager may read."""
    status = "RUNNING" if STATE["running"] else "EXITED"
    return {"id": "pod123", "status": status, "actions": ACTIONS[status]}


def problem(status: int, title: str) -> bytes:
    """An RFC 9457 error body, as v2 sends with every error."""
    return json.dumps({"title": title, "status": status, "detail": title}).encode()


def valid_action(body) -> bool:
    """A start or stop body as PodActionRequest allows: "action", plus "stopAt" for a start."""
    if not isinstance(body, dict) or body.get("action") not in ("start", "stop"):
        return False
    if "stopAt" in body and (body["action"] != "start" or not isinstance(body["stopAt"], str)):
        return False
    return set(body) <= {"action", "stopAt"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, status: int, body: bytes = b"{}") -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == "Bearer rp-key":
            return True
        STATE["bad_auth"] += 1
        self._reply(401, problem(401, "unauthorized"))
        return False

    def do_GET(self):
        with LOCK:
            if self.path == "/health":
                if STATE["running"] and STATE["polls_left"] > 0:
                    STATE["polls_left"] -= 1
                    return self._reply(503)
                return self._reply(200 if STATE["running"] else 503)
            if self.path == POD:
                STATE["calls"].append(("GET", self.path, None))
                if not self._authorized():
                    return None
                if STATE["read_reply"] == "drop":          # the connection closes, no reply
                    return None
                if STATE["read_reply"] == "cut":           # the reply stops before its end
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b'{"status": "EX')
                    return None
                if STATE["read_reply"]:
                    return self._reply(*STATE["read_reply"])
                return self._reply(200, json.dumps(pod()).encode())
        self._reply(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        with LOCK:
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw.decode(errors="replace")
            STATE["calls"].append(("POST", self.path, body))
            if not self._authorized():
                return None
            if self.path != POD + "/action":
                return self._reply(404, problem(404, "not found"))
            if self.headers.get("Content-Type") != "application/json" or not valid_action(body):
                STATE["bad_requests"] += 1
                return self._reply(422, problem(422, "validation failed"))
            action = body["action"]
            if action not in pod()["actions"]:
                STATE["conflicts"] += 1
                return self._reply(409, problem(409, f"cannot {action} a pod that is {pod()['status']}"))
            if action == "start" and STATE["limited"]:
                STATE["conflicts"] += 1
                return self._reply(409, problem(409, "GPU concurrency limit exceeded"))
            if action == "start":
                STATE["starts"] += 1
                STATE["running"], STATE["polls_left"] = True, STATE["warm_polls"]
            else:
                STATE["stops"] += 1
                STATE["running"] = False
            return self._reply(200, json.dumps(pod()).encode())


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def start() -> tuple[ThreadingHTTPServer, int]:
    server = QuietServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]
