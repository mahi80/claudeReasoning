from __future__ import annotations

import base64
from collections import Counter
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TMP = tempfile.TemporaryDirectory(prefix="integrations-tests-")
STATE = Path(TMP.name)
WORKSPACE = STATE / "workspace"
WORKSPACE.mkdir()
SANDBOX_LOG = STATE / "sandbox.log"
SANDBOX = json.dumps([sys.executable, str(ROOT / "tests" / "sandbox_shim.py"), str(SANDBOX_LOG)])
os.environ.update(AGENT_WORKSPACE=str(WORKSPACE), AGENT_TRACE=str(STATE / "trace.jsonl"),
                  AGENT_CHECKPOINTS=str(STATE / "checkpoints"), LLM_API_KEY="EMPTY", AGENT_SANDBOX_COMMAND=SANDBOX,
                  TEST_GITHUB_TOKEN="test-github-secret", TEST_GITLAB_TOKEN="test-gitlab-secret",
                  TEST_JIRA_TOKEN="test-jira-secret", TEST_JIRA_USER="test@example.invalid")
sys.path.insert(0, str(ROOT / "harness"))
import httpx
import integrations as i
import mini_harness as h

SHA = "a" * 40
# written out, not taken from i.READS, so that a write moved into READS fails the write-approval test
WRITES = {"create_issue", "update_issue", "comment_issue", "create_branch", "commit_files", "create_request",
          "comment_request", "review_request", "approve_request", "merge_request", "transition_issue"}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.response = None
        self.config = STATE / "integrations.json"
        self.spec = {"services": {service: {
            "url": f"https://{service}.example" + ("/api/v4" if service == "gitlab" else "/rest/api/3" if service == "jira" else ""),
            "token_env": f"TEST_{service.upper()}_TOKEN", "tools": sorted(i.SUPPORTED[service]),
            "resources": ["team/repo" if service == "github" else "group/repo" if service == "gitlab" else "PROJ"]}
            for service in i.SUPPORTED}}
        self.load()

    def load(self):
        i.close()
        self.config.write_text(json.dumps(self.spec), encoding="utf-8")
        self.names = i.load_config(str(self.config))
        for connector in i.CLIENTS:
            headers = dict(connector.client.headers)
            connector.client.close()
            connector.client = httpx.Client(transport=httpx.MockTransport(self.handle), headers=headers,
                                            follow_redirects=False, trust_env=False)

    def handle(self, request):
        self.requests.append(request)
        if self.response:
            return self.response(request)
        path = request.url.path
        if request.method == "GET" and path.startswith("/rest/api/3/issue/"):
            data = {"id": "10012", "key": "PROJ-12", "fields": {"project": {"key": "PROJ"}}}
        elif request.method == "GET" and path == "/repos/team/repo/pulls/12":
            data = {"head": {"sha": SHA}}
        elif request.method == "GET" and "/git/ref/" in path:
            data = {"object": {"sha": SHA}}
        elif request.method == "GET" and "/git/commits/" in path:
            data = {"tree": {"sha": "b" * 40}}
        elif request.method == "POST" and path.endswith("/git/trees"):
            data = {"sha": "c" * 40}
        elif request.method == "POST" and path.endswith("/git/commits"):
            data = {"sha": "d" * 40}
        elif request.method == "GET" and "/repository/branches/" in path:
            data = {"commit": {"id": SHA}}
        elif request.method == "GET" and ("/contents/" in path or "/repository/files/" in path):
            data = {"content": base64.b64encode(b"print('hello')\n").decode(), "encoding": "base64", "last_commit_id": SHA}
        else:
            data = {"ok": True}
        return httpx.Response(200, json=data)

    def tearDown(self):
        i.close()

    def arguments(self, service, operation):
        values = {"resource": self.spec["services"][service]["resources"][0], "path": "src/app.py", "ref": "main", "page": 2,
                  "cursor": "next-page", "issue": "PROJ-12" if service == "jira" else "12", "number": 12,
                  "branch": "feature/task", "source": "main", "target": "main", "expected_head": SHA,
                  "message": "Implement task", "files": [{"path": "src/app.py", "content": "print('hello')\n"}],
                  "title": "Implement feature", "body": "Description", "verdict": "REQUEST_CHANGES", "transition": "31"}
        return {key: values[key] for key in i.fields_for(service, operation)}

    def execute(self, service, operation, arguments=None):
        name = f"{service}__{operation}"
        return h.execute({"name": name, "arguments": json.dumps(arguments or self.arguments(service, operation))},
                         {name: h.REGISTRY[name]}, Counter())

    def test_all_supported_provider_operations_dispatch(self):
        with patch.object(h, "ask_operator", return_value=True):
            for service, operations in i.SUPPORTED.items():
                for operation in sorted(operations):
                    with self.subTest(service=service, operation=operation):
                        before = len(self.requests)
                        result = self.execute(service, operation)
                        self.assertFalse(result.startswith("ERROR"), result)
                        self.assertGreater(len(self.requests), before)

    def test_reads_do_not_request_approval(self):
        with patch.object(h, "ask_operator") as ask:
            for service in i.SUPPORTED:
                self.assertFalse(self.execute(service, "list_issues").startswith("ERROR"))
            ask.assert_not_called()

    def test_every_write_denied_before_http_even_with_auto_approve(self):
        self.assertEqual(set(i.FIELDS) - i.READS, WRITES)
        for name in self.names:
            self.assertEqual(h.REGISTRY[name].operator_only, name.split("__", 1)[1] in WRITES, name)
        with patch.object(h, "ask_operator", return_value=False) as ask, patch.object(h, "AUTO_APPROVE", True):
            for service, operations in i.SUPPORTED.items():
                for operation in operations & WRITES:
                    self.assertTrue(self.execute(service, operation).startswith("DENIED"))
            self.assertGreater(ask.call_count, 0)
        self.assertEqual(self.requests, [])

    def test_unattended_writes_fail_closed(self):
        with patch.object(h, "ask_operator", h.no_operator), patch.object(h, "AUTO_APPROVE", True):
            self.assertTrue(self.execute("github", "create_issue").startswith("DENIED"))
        self.assertEqual(self.requests, [])

    def test_authentication_stays_on_configured_provider(self):
        for service in i.SUPPORTED:
            self.execute(service, "list_issues")
            request = self.requests[-1]
            self.assertEqual(request.url.host, f"{service}.example")
            if service == "gitlab":
                self.assertEqual(request.headers["PRIVATE-TOKEN"], "test-gitlab-secret")
                self.assertNotIn("Authorization", request.headers)
            else:
                self.assertEqual(request.headers["Authorization"], f"Bearer test-{service}-secret")

    def test_jira_cloud_basic_auth_uses_environment_only(self):
        self.spec["services"]["jira"]["user_env"] = "TEST_JIRA_USER"
        self.load()
        self.execute("jira", "get_issue")
        encoded = self.requests[-1].headers["Authorization"].split(" ", 1)[1]
        self.assertEqual(base64.b64decode(encoded).decode(), "test@example.invalid:test-jira-secret")
        self.assertNotIn("test-jira-secret", json.dumps(h.REGISTRY["jira__get_issue"].schema()))

    def test_cross_resource_and_cross_project_issue_access_rejected(self):
        for service in i.SUPPORTED:
            arguments = self.arguments(service, "get_issue")
            arguments["resource"] = "OTHER" if service == "jira" else "other/repo"
            self.assertTrue(self.execute(service, "get_issue", arguments).startswith("ERROR"))
        arguments = self.arguments("jira", "get_issue") | {"issue": "OTHER-12"}
        self.assertTrue(self.execute("jira", "get_issue", arguments).startswith("ERROR"))
        self.assertEqual(self.requests, [])

    def test_github_and_gitlab_refuse_issues_that_are_not_plain_numbers_before_any_request(self):
        # "1\u0662" too: \d matches any Unicode digit, so a [1-9]\d* check would let it through
        issues = ("abc", "-1", "1e3", "\u0661\u0662", "1\u0662", "12/comments", "../13", "12/../../pulls/3/merge",
                  "12?state=all", "12#top", "12%2F..%2F13")
        with patch.object(h, "ask_operator", return_value=True):
            for service in ("github", "gitlab"):
                for operation in ("get_issue", "update_issue", "comment_issue"):
                    for issue in issues:
                        with self.subTest(service=service, operation=operation, issue=issue):
                            arguments = self.arguments(service, operation) | {"issue": issue}
                            self.assertTrue(self.execute(service, operation, arguments).startswith("ERROR"))
        self.assertEqual(self.requests, [])

    def test_paths_and_refs_cannot_rewrite_endpoint(self):
        for path in ("../secret", "/outside", "a/../b", "a%2F..%2Fsecret", "a\\b", "a?ref=other", "a//b"):
            for service in ("github", "gitlab"):
                arguments = self.arguments(service, "read_file") | {"path": path}
                self.assertTrue(self.execute(service, "read_file", arguments).startswith("ERROR"))
        for ref in ("../main", "main?other", "main\n", "a//b", "a@{b", "a.lock"):
            arguments = self.arguments("github", "read_file") | {"ref": ref}
            self.assertTrue(self.execute("github", "read_file", arguments).startswith("ERROR"))
        self.assertEqual(self.requests, [])

    def test_bad_types_unknown_fields_and_operation_injection_rejected(self):
        for extra in ({"page": True}, {"page": 0}, {"url": "https://outside.example"},
                      {"operation": "create_issue"}, {"client": "other"}):
            self.assertTrue(self.execute("github", "list_issues",
                                        self.arguments("github", "list_issues") | extra).startswith("ERROR"))
        self.assertEqual(self.requests, [])

    def test_config_requires_explicit_tools_resources_and_external_credentials(self):
        cases = ({"tools": []}, {"tools": ["run_shell"]}, {"resources": []},
                 {"resources": ["../repo"]}, {"token_env": "MISSING_TEST_CREDENTIAL"},
                 {"token": "not-allowed"}, {"url": "http://public.example"},
                 {"url": "https://user:password@provider.example"}, {"url": "https://provider.example?token=secret"})
        original = dict(self.spec["services"]["github"])
        for change in cases:
            with self.subTest(change=change):
                i.close()
                self.spec["services"]["github"] = original | change
                self.config.write_text(json.dumps(self.spec))
                with self.assertRaises((ValueError, TypeError)):
                    i.load_config(str(self.config))
                self.assertFalse(i.REGISTERED)
                self.assertFalse(i.CLIENTS)
        with self.assertRaisesRegex(ValueError, "outside"):
            i.load_config(str(WORKSPACE / "config.json"))

    def test_real_clients_follow_no_redirects_and_take_no_settings_from_the_environment(self):
        i.close()
        i.load_config(str(self.config))         # the clients load_config builds, before load() swaps them
        self.assertEqual(len(i.CLIENTS), len(i.SUPPORTED))
        for connector in i.CLIENTS:
            self.assertFalse(connector.client.follow_redirects, connector.service)
            self.assertFalse(connector.client.trust_env, connector.service)

    def test_redirect_does_not_send_credentials_elsewhere(self):
        self.response = lambda request: httpx.Response(302, headers={"Location": "https://outside.example/steal"})
        self.assertIn("HTTP 302", self.execute("github", "list_issues"))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.host, "github.example")

    def test_provider_errors_do_not_expose_response_secrets(self):
        self.response = lambda request: httpx.Response(403, text="secret body test-github-secret")
        result = self.execute("github", "list_issues")
        self.assertIn("HTTP 403", result)
        self.assertNotIn("secret body", result)
        self.assertNotIn("test-github-secret", result)

    def test_uncertain_writes_report_unknown_outcome_without_retry(self):
        def timeout(request):
            raise httpx.ReadTimeout("private provider body", request=request)
        self.response = timeout
        with patch.object(h, "ask_operator", return_value=True):
            result = self.execute("github", "create_request")
        self.assertIn("unknown", result)
        self.assertNotIn("private provider body", result)
        self.assertEqual(len(self.requests), 1)

    def test_returned_credentials_are_redacted(self):
        self.response = lambda request: httpx.Response(200, json={"echo": "Bearer test-github-secret"})
        self.assertNotIn("test-github-secret", self.execute("github", "list_issues"))

    def test_repository_files_are_decoded_as_text(self):
        for service in ("github", "gitlab"):
            result = json.loads(self.execute(service, "read_file"))
            self.assertEqual(result["content"], "print('hello')\n")
            self.assertEqual(result["encoding"], "utf-8")

    def test_github_list_files_on_a_file_path_is_decoded_and_redacted_like_read_file(self):
        content = base64.b64encode(b"token = 'test-github-secret'\n").decode()
        self.response = lambda request: httpx.Response(200, json={"type": "file", "path": "src/app.py",
                                                                  "encoding": "base64", "content": content})
        for operation in ("read_file", "list_files"):
            with self.subTest(operation=operation):
                result = json.loads(self.execute("github", operation))
                self.assertEqual((result["content"], result["encoding"]), ("token = '[redacted]'\n", "utf-8"))
        listing = [{"type": "file", "name": "app.py", "path": "src/app.py"}]
        self.response = lambda request: httpx.Response(200, json=listing)
        arguments = self.arguments("github", "list_files") | {"path": "src"}
        self.assertEqual(json.loads(self.execute("github", "list_files", arguments)), listing)

    def test_pagination_is_passed_to_each_provider(self):
        for service in ("github", "gitlab"):
            self.execute(service, "request_diff")
            self.assertEqual(self.requests[-1].url.params["page"], "2")
            self.assertEqual(self.requests[-1].url.params["per_page"], "20")
        self.execute("jira", "list_issues")
        params = self.requests[-1].url.params
        self.assertEqual(params["nextPageToken"], "next-page")
        self.assertEqual(params["jql"], 'project = "PROJ" ORDER BY created DESC')

    def test_merges_and_reviews_pin_the_expected_commit(self):
        with patch.object(h, "ask_operator", return_value=True):
            for service in ("github", "gitlab"):
                self.execute(service, "merge_request")
                self.assertEqual(json.loads(self.requests[-1].content)["sha"], SHA)
            self.execute("github", "review_request")
            self.assertEqual(json.loads(self.requests[-1].content)["commit_id"], SHA)
            self.execute("gitlab", "approve_request")
            self.assertEqual(json.loads(self.requests[-1].content)["sha"], SHA)

    def test_github_commit_never_force_pushes(self):
        with patch.object(h, "ask_operator", return_value=True):
            result = self.execute("github", "commit_files")
        self.assertFalse(result.startswith("ERROR"), result)
        self.assertEqual(self.requests[-1].method, "PATCH")
        self.assertFalse(json.loads(self.requests[-1].content)["force"])
        commit = next(r for r in self.requests if r.method == "POST" and r.url.path.endswith("/git/commits"))
        self.assertEqual(json.loads(commit.content)["parents"], [SHA])

    def test_stale_branch_head_cannot_publish(self):
        with patch.object(h, "ask_operator", return_value=True):
            for service in ("github", "gitlab"):
                args = self.arguments(service, "commit_files") | {"expected_head": "f" * 40}
                self.assertIn("head changed", self.execute(service, "commit_files", args))
        self.assertTrue(all(request.method == "GET" for request in self.requests))

    def test_short_too_long_or_non_hex_expected_heads_are_refused_before_any_request(self):
        pinned = (("github", "commit_files"), ("github", "review_request"), ("github", "merge_request"),
                  ("gitlab", "commit_files"), ("gitlab", "approve_request"), ("gitlab", "merge_request"))
        with patch.object(h, "ask_operator", return_value=True):
            for service, operation in pinned:
                for head in ("a" * 7, "a" * 39, "g" * 40, "a" * 65, "main", "HEAD", SHA + "\n", "A" * 39 + "Z"):
                    with self.subTest(service=service, operation=operation, head=head):
                        arguments = self.arguments(service, operation) | {"expected_head": head}
                        self.assertTrue(self.execute(service, operation, arguments).startswith("ERROR"))
        self.assertEqual(self.requests, [])

    def test_gitlab_commit_uses_per_file_concurrency_guard(self):
        with patch.object(h, "ask_operator", return_value=True):
            self.execute("gitlab", "commit_files")
        action = json.loads(self.requests[-1].content)["actions"][0]
        self.assertEqual(action["action"], "update")
        self.assertEqual(action["last_commit_id"], SHA)
        self.assertNotIn("force", json.loads(self.requests[-1].content))

    def test_jira_mutations_use_adf_and_explicit_transition(self):
        with patch.object(h, "ask_operator", return_value=True):
            self.execute("jira", "create_issue")
            fields = json.loads(self.requests[-1].content)["fields"]
            self.assertEqual(fields["project"], {"key": "PROJ"})
            self.assertEqual(fields["description"]["type"], "doc")
            self.execute("jira", "transition_issue")
            self.assertEqual(json.loads(self.requests[-1].content), {"transition": {"id": "31"}})

    def test_duplicate_registration_is_rejected_without_removing_existing_tools(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            i.load_config(str(self.config))
        self.assertEqual(set(self.names), i.REGISTERED)

    def test_scope_and_worker_grants_remain_explicit(self):
        name = "github__list_issues"
        result = h.execute({"name": name, "arguments": json.dumps(self.arguments("github", "list_issues"))}, {}, Counter())
        self.assertIn("unknown tool", result)
        self.assertEqual(self.requests, [])
        self.assertEqual(h.REGISTRY[name].parameters["properties"]["resource"]["enum"], ["team/repo"])

    def test_moved_jira_issues_are_refused_for_reads_and_writes(self):
        self.response = lambda request: httpx.Response(200, json={
            "id": "10012", "key": "OTHER-1", "fields": {"project": {"key": "OTHER"}}})
        with patch.object(h, "ask_operator", return_value=True):
            for operation in ("get_issue", "update_issue", "comment_issue", "list_transitions", "transition_issue"):
                with self.subTest(operation=operation):
                    self.assertIn("not in the configured project", self.execute("jira", operation))
        self.assertEqual(len(self.requests), 5)
        self.assertTrue(all(request.method == "GET" for request in self.requests))

    def test_jira_writes_and_transitions_use_verified_numeric_id(self):
        with patch.object(h, "ask_operator", return_value=True):
            for operation, suffix in (("update_issue", ""), ("comment_issue", "/comment"),
                                      ("list_transitions", "/transitions"), ("transition_issue", "/transitions")):
                with self.subTest(operation=operation):
                    self.assertFalse(self.execute("jira", operation).startswith("ERROR"))
                    self.assertEqual(self.requests[-2].method, "GET")
                    self.assertEqual(self.requests[-2].url.path, "/rest/api/3/issue/PROJ-12")
                    self.assertEqual(self.requests[-1].url.path, "/rest/api/3/issue/10012" + suffix)

    def test_github_review_rejects_a_changed_head_before_posting(self):
        self.response = lambda request: httpx.Response(200, json={"head": {"sha": "f" * 40}})
        with patch.object(h, "ask_operator", return_value=True):
            self.assertIn("head changed", self.execute("github", "review_request"))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].method, "GET")

    def test_gitlab_file_reads_pin_the_checked_head(self):
        with patch.object(h, "ask_operator", return_value=True):
            self.assertFalse(self.execute("gitlab", "commit_files").startswith("ERROR"))
        files = [r for r in self.requests if r.method == "GET" and "/repository/files/" in r.url.path]
        self.assertEqual([r.url.params["ref"] for r in files], [SHA])

    def test_successful_write_at_deadline_is_recorded_before_stopping(self):
        budget = h.RunBudget(h.EFFORTS["low"])
        def respond(request):
            budget.deadline = 0
            return httpx.Response(201, json={"number": 123})
        self.response = respond
        with patch.object(h, "ask_operator", return_value=True), patch.object(h, "BUDGET") as context:
            context.get.return_value = budget
            result = self.execute("github", "create_issue")
            self.assertIn("123", result)
            self.assertIn("123", h.published_note())
            with self.assertRaises(h.BudgetExceeded):
                self.execute("github", "create_issue")
        self.assertEqual(len(self.requests), 1)
        records = [json.loads(line) for line in h.TRACE_FILE.read_text().splitlines()]
        self.assertTrue(any(row["event"] == "published" and "123" in row["result"] for row in records))

    def test_completed_write_is_checkpointed_when_next_call_stops(self):
        budget = h.RunBudget(h.EFFORTS["low"])
        def respond(request):
            budget.deadline = 0
            return httpx.Response(201, json={"number": 456})
        self.response = respond
        task = "deadline publication checkpoint"
        name = "github__create_issue"
        calls = [{"id": f"call-{n}", "name": name, "arguments": json.dumps(self.arguments("github", "create_issue"))}
                 for n in range(2)]
        token = h.BUDGET.set(budget)
        try:
            with patch.object(h, "ask_operator", return_value=True), patch.object(h, "call_model", return_value=h.Reply("", calls)):
                answer = h.run_agent(task, "fixture", [name], effort="low")
            self.assertIn("456", answer)
            state = json.loads(h.checkpoint_file(task).read_text())
            results = [turn["content"] for turn in state["turns"] if turn["role"] == "tool"]
            self.assertIn("456", results[0])
            self.assertIn("stopped", results[1])
        finally:
            h.BUDGET.reset(token)
        self.assertEqual(len(self.requests), 1)

    def test_shared_budget_deadline_still_stops_network_calls(self):
        with patch.object(h, "time_left", side_effect=h.BudgetExceeded("time budget")):
            with self.assertRaises(h.BudgetExceeded):
                i.CLIENTS[0].call("list_issues", **self.arguments("github", "list_issues"))
        self.assertEqual(self.requests, [])

    def test_connectors_are_refused_without_a_valid_sandbox(self):
        for sandbox, reason in (("", "Connectors need AGENT_SANDBOX_COMMAND"), ("[]", "JSON list"),
                                ('"sudo"', "JSON list"), ('["sudo", 1]', "JSON list"), ("{", "")):
            with self.subTest(sandbox=sandbox), patch.object(h, "SANDBOX", sandbox):
                with self.assertRaisesRegex(ValueError, reason):
                    self.load()
                self.assertEqual(i.REGISTERED, set())
                self.assertFalse(any("__" in name for name in h.REGISTRY))

    def test_shell_commands_run_through_the_sandbox(self):
        SANDBOX_LOG.unlink(missing_ok=True)
        direct = [sys.executable, "-c", "print('direct')"]
        with patch.object(h, "AUTO_APPROVE", True):
            self.assertIn("sandboxed", h.run_shell("echo sandboxed"))
            with patch.object(h, "read_only_args", return_value=direct):
                self.assertIn("direct", h.run_shell("cat notes.txt"))
        commands = [json.loads(line) for line in SANDBOX_LOG.read_text().splitlines()]
        self.assertEqual(commands, [h.shell_argv("echo sandboxed"), direct])

    def test_gitlab_quick_actions_are_refused_in_every_text_write(self):
        commands = ("/approve", "/merge", "/move other/project", "/rebase", "/unapprove", "/close",
                    "/assign @someone", "/label ~admin", "/target_branch other", "/submit_review", "/copy_metadata !1",
                    "/clone other/project", "/promote", "/award :+1:", "/draft", "/ready", "/spend 1h")
        placements = ("{}", "Looks good.\n{}", "  {}", "Intro\n```\n/fine\n```\n{}",
                      "```\n{}", "~~~\n{}\n~~~", "```\n```\n{}", "````\n{}\n````", "```\n{}\n``` ")
        with patch.object(h, "ask_operator", return_value=True):
            for operation in sorted(i.GITLAB_TEXT):
                for command in commands:
                    for placement in placements:
                        body = placement.format(command)
                        with self.subTest(operation=operation, body=body):
                            result = self.execute("gitlab", operation, self.arguments("gitlab", operation) | {"body": body})
                            self.assertIn("quick actions", result)
                            self.assertIn("Nothing was sent", result)
        self.assertEqual(self.requests, [])

    def test_gitlab_text_with_slashes_in_code_blocks_or_mid_line_is_sent(self):
        bodies = ("Run it:\n```sh\n/usr/bin/env python app.py\n```\nDone.", "See src/app.py and a/b paths",
                  "Ratio is 1/2", "```\n/merge\n```")
        with patch.object(h, "ask_operator", return_value=True):
            for body in bodies:
                with self.subTest(body=body):
                    result = self.execute("gitlab", "comment_request", self.arguments("gitlab", "comment_request") | {"body": body})
                    self.assertFalse(result.startswith("ERROR"), result)
                    self.assertEqual(json.loads(self.requests[-1].content)["body"], body)

    def test_github_slash_lines_are_ordinary_text(self):
        with patch.object(h, "ask_operator", return_value=True):
            result = self.execute("github", "comment_issue", self.arguments("github", "comment_issue") | {"body": "/merge"})
        self.assertFalse(result.startswith("ERROR"), result)

    def test_carriage_returns_in_written_text_are_refused(self):
        with patch.object(h, "ask_operator", return_value=True):
            for service, operation, key in (("gitlab", "comment_issue", "body"), ("github", "create_request", "body"),
                                            ("jira", "comment_issue", "body"), ("gitlab", "commit_files", "message")):
                with self.subTest(service=service, operation=operation):
                    arguments = self.arguments(service, operation) | {key: "Fine\r/merge"}
                    self.assertIn("carriage returns", self.execute(service, operation, arguments))
        self.assertEqual(self.requests, [])

    def test_closing_keywords_cannot_close_issues_in_other_projects(self):
        cases = {"github": ("Fixes other/repo#3", "Closes team/other#1", "resolves https://github.example/other/repo/issues/9",
                            "Implements #1, fixes evil/repo#2", "closing: other/repo#4"),
                 "gitlab": ("Closes other/project#3", "Fixes group/sub/other#1", "Resolves project#2",
                            "Closes https://gitlab.example/other/project/-/issues/7", "fixed group/repo#1 and other/x#2",
                            "Implementing other/project!4")}
        with patch.object(h, "ask_operator", return_value=True):
            for service, texts in cases.items():
                for text in texts:
                    for operation, key in (("create_request", "body"), ("commit_files", "message")):
                        with self.subTest(service=service, operation=operation, text=text):
                            arguments = self.arguments(service, operation) | {key: "Summary\n" + text}
                            self.assertIn("outside the configured project", self.execute(service, operation, arguments))
        self.assertEqual(self.requests, [])

    def test_closing_keywords_for_the_configured_project_are_sent(self):
        texts = {"github": ("Fixes #3", "Closes team/repo#4", "Fixes #3 and #4",
                            "Mentions other/repo#3 for context"),
                 "gitlab": ("Closes #3", "Fixes group/repo#4", "Related to other/project#3")}
        with patch.object(h, "ask_operator", return_value=True):
            for service, bodies in texts.items():
                for body in bodies:
                    with self.subTest(service=service, body=body):
                        result = self.execute(service, "create_request", self.arguments(service, "create_request") | {"body": body})
                        self.assertFalse(result.startswith("ERROR"), result)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        i.close()
        h.client.close()
        TMP.cleanup()
