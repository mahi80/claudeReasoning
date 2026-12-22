from __future__ import annotations

import importlib
import json
import os
import random
import re
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))
NOT_RUN = "ERROR: not run: the run had already stopped."
WORDS = "I am reading the next page of each record and checking it against the task. "


class ReviewEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="review-evidence-")
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        with patch.dict(os.environ, {"LLM_API_KEY": "EMPTY", "LLM_BASE_URL": "http://127.0.0.1:9/v1",
                                     "AGENT_WORKSPACE": str(root / "workspace"),
                                     "AGENT_TRACE": str(root / "trace.jsonl"),
                                     "AGENT_CHECKPOINTS": str(root / "checkpoints"),
                                     "AGENT_MAX_COST_USD": "0"}):
            cls.h = importlib.import_module("mini_harness")
        cls.addClassCleanup(cls.h.client.close)

    def setUp(self):
        self.budget = self.h.RunBudget(self.h.EFFORTS["xhigh"])
        self.budget.observations = [{"agent": "worker", "tool": "read_file",
                                     "arguments": json.dumps({"path": f"fixture-{n}.txt"}),
                                     "result": "retained result " * 20} for n in range(45)]
        budget = self.h.BUDGET.set(self.budget)
        scope = self.h.TOOL_SCOPE.set(("read_file", "list_dir", "think", "list_evidence", "read_evidence"))
        self.addCleanup(self.h.BUDGET.reset, budget)
        self.addCleanup(self.h.TOOL_SCOPE.reset, scope)

    def enable_evidence(self):
        token = self.h.REVIEW_EVIDENCE.set(tuple(dict(row) for row in self.budget.observations))
        self.addCleanup(self.h.REVIEW_EVIDENCE.reset, token)

    def test_long_review_lists_every_record_within_the_bound(self):
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.assertEqual(self.h.review("review fixture", "answer", "xhigh"), "PASS")
        brief, system, tools = agent.call_args.args[:3]
        activity = brief.split("\n\n[Runtime-observed tool activity]\n", 1)[1]
        metadata = json.loads(activity)
        self.assertEqual(metadata["total_records"], 45)
        self.assertTrue(metadata["indexed"])
        self.assertLessEqual(len(activity.encode("utf-8")), self.h.MAX_TOOL_CHARS)
        self.assertEqual([item["index"] for item in metadata["items"]], list(range(45)))
        self.assertTrue(all(item["result_chars"] == 320 and item["tool"] == "read_file"
                            for item in metadata["items"]))
        self.assertEqual(set(tools), {"read_file", "list_dir", "think", "list_evidence", "read_evidence"})
        self.assertIn("retained", system)

    def test_brief_keeps_small_records_whole_and_shortens_only_the_large_one(self):
        self.budget.observations = [
            {"agent": "main", "tool": "load_skill", "arguments": '{"name":"arithmetic"}',
             "result": "Use demo__add for sums. " * 900},
            {"agent": "worker", "tool": "demo__add", "arguments": '{"a":2,"b":3}', "result": "5"},
            {"agent": "worker", "tool": "write_file", "arguments": '{"path":"report.txt"}',
             "result": "wrote 5 characters to report.txt"}]
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.h.review("review fixture", "answer", "xhigh")
        activity = agent.call_args.args[0].split("\n\n[Runtime-observed tool activity]\n", 1)[1]
        items = json.loads(activity)["items"]
        self.assertLessEqual(len(activity.encode("utf-8")), self.h.MAX_TOOL_CHARS)
        self.assertEqual((items[1]["arguments"], items[1]["result"]), ('{"a":2,"b":3}', "5"))
        self.assertEqual(items[2]["result"], "wrote 5 characters to report.txt")
        self.assertEqual(items[0]["result_chars"], len(self.budget.observations[0]["result"]))
        self.assertIn("characters clipped", items[0]["result"])

    def test_a_brief_too_short_for_every_entry_keeps_both_ends_and_names_the_middle(self):
        # Past about 55 records not even a bare entry for each fits. The brief keeps the first
        # records and the last, such as the coding gate's check, and names the ones between.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "retained result " * 20} for n in range(119)]
        self.budget.observations.append({"agent": "gate", "tool": "run_checks",
                                         "arguments": json.dumps({"name": "tests", "reason": "final coding gate"}),
                                         "result": "exit=1\n2 failed"})
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.h.review("review fixture", "answer", "xhigh")
        activity = agent.call_args.args[0].split("\n\n[Runtime-observed tool activity]\n", 1)[1]
        self.assertLessEqual(len(activity.encode("utf-8")), self.h.MAX_TOOL_CHARS)
        brief = json.loads(activity)
        indices = [item["index"] for item in brief["items"]]
        head = next(n for n, index in enumerate(indices) if index != n)        # where the newest records start
        first, last = indices[:head], indices[head:]
        self.assertEqual(first, list(range(len(first))))
        self.assertEqual(last, list(range(120 - len(last), 120)))
        self.assertLessEqual(abs(len(first) - len(last)), 1)
        self.assertGreater(len(first), 20)
        self.assertEqual(brief["note"], f"Entries are shortened and records {len(first)} to {119 - len(last)} are left "
                                        f"out: list_evidence(offset={len(first)}) lists them, read_evidence(index, "
                                        "offset=0) reads each in full.")
        self.assertEqual((brief["items"][-1]["agent"], brief["items"][-1]["failed"]), ("gate", True))
        self.assertEqual(set(brief), {"total_records", "indexed", "note", "items"})
        self.enable_evidence()                    # the named offset lists every record left out
        offset, listed = len(first), []
        while offset is not None and offset < last[0]:
            page = json.loads(self.h.list_evidence(offset))
            listed += [item["index"] for item in page["items"]]
            offset = page["next_offset"]
        self.assertEqual(listed[:last[0] - len(first)], list(range(len(first), last[0])))

    def test_a_brief_with_room_for_one_entry_keeps_the_newest_record(self):
        evidence = tuple({"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 400} for _ in range(80))
        for limit in range(300, 2000):
            brief = json.loads(self.h.evidence_brief(evidence, limit))
            if brief.get("items"):
                break
        self.assertEqual([item["index"] for item in brief["items"]], [79])
        self.assertTrue(brief["note"].startswith("Entries are shortened and records 0 to 78 are left out: "
                                                 "list_evidence(offset=0) lists them"))
        self.assertLessEqual(len(self.h.evidence_brief(evidence, limit).encode("utf-8")), limit)
        self.assertEqual(json.loads(self.h.evidence_brief(evidence, 100)), {"total_records": 80, "indexed": True})

    def test_the_envelope_of_a_brief_naming_the_records_left_out_takes_the_room_a_listing_of_the_oldest_did(self):
        # In a tight room the brief's length is what the reviewer's pages lose, and a few bytes
        # more can make a review that just finished reach its step limit. So, from 10 to 99
        # records, the note naming both ends needs exactly the room that c389ebc's note and its
        # "more_from" offset did; one byte less fits none at all. Only the envelope matches: from
        # 11 records on, the newest entries this brief keeps carry longer indices than the oldest
        # c389ebc's kept, so a room can hold one entry fewer.
        note = ("Entries are shortened. read_evidence(index, offset=0) returns one record in full; "
                "list_evidence(offset=0) indexes every record.")
        for total in (10, 30, 55, 99):
            evidence = tuple({"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 2000}
                             for _ in range(total))
            room = len(self.h.json_text({"total_records": total, "indexed": True, "note": note, "items": [],
                                         "more_from": total}))
            with self.subTest(total=total):
                self.assertEqual(json.loads(self.h.evidence_brief(evidence, room))["items"], [])
                self.assertEqual(json.loads(self.h.evidence_brief(evidence, room - 1)), {"total_records": total, "indexed": True})
                entry = len(self.h.json_text(self.h.evidence_entry(total - 1, evidence[0], 0))) + 2
                self.assertEqual(len(json.loads(self.h.evidence_brief(evidence, room + entry))["items"]), 1)

    def test_a_brief_of_bare_entries_fits_its_limit_wherever_it_takes_one_entry_more(self):
        # evidence_brief charges every bare entry its UTF-8 bytes and 2 for a ", ", the first one
        # too, though no ", " goes before it. review() shrinks a brief that comes out too long, so
        # only evidence_brief itself shows a miscount. Between the limits at which the brief takes
        # one entry more it does not change, so check each such limit and one either side, from the
        # envelope's size to where every entry fits at width 0. The newest record, kept first, comes
        # from a subagent whose label quotes a French task.
        evidence = tuple({"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                          "result": "retained result " * 20} for n in range(11))
        evidence += ({"agent": "worker (résumer les tâches de l'été : élève, café, déjà vu)", "tool": "run_checks",
                      "arguments": json.dumps({"name": "tests"}), "result": "exit=1\n2 failed"},)
        total = len(evidence)
        envelope = len(self.h.json_text({"total_records": total, "indexed": True, "note": (
            f"Entries are shortened and records {total} to {total} are left out: list_evidence(offset={total}) "
            "lists them, read_evidence(index, offset=0) reads each in full."), "items": []}).encode("utf-8"))
        listing = len(self.h.json_text({"total_records": total, "indexed": True, "note": (
            "Entries are shortened. read_evidence(index, offset=0) returns one record in full; "
            "list_evidence(offset=0) indexes every record."),
            "items": [self.h.evidence_entry(i, row, 0) for i, row in enumerate(evidence)]}).encode("utf-8"))

        def kept(limit):
            return len(json.loads(self.h.evidence_brief(evidence, limit))["items"])
        steps = []
        for count in range(1, total):                 # the least limit at which `count` entries are kept
            low, high = envelope, listing
            while high - low > 1:
                middle = (low + high) // 2
                low, high = (low, middle) if kept(middle) >= count else (middle, high)
            steps.append(high)
        over = []
        for limit in sorted({envelope, listing - 1} | {step + n for step in steps for n in (-1, 0, 1)}):
            brief = self.h.evidence_brief(evidence, limit)
            self.assertTrue(json.loads(brief)["note"].startswith("Entries are shortened and records "), limit)
            if len(brief.encode("utf-8")) > limit:
                over.append((limit, len(brief.encode("utf-8"))))
        self.assertEqual(over, [])
        self.assertEqual([kept(step) for step in steps], list(range(1, total)))      # briefs of 1 to 11 entries

    def test_record_pages_fill_the_tool_limit(self):
        self.budget.observations[0]["result"] = "Use demo__add for sums. " * 900     # 21,600 characters
        self.enable_evidence()
        offset, pages = 0, []
        while offset is not None:
            text = self.h.read_evidence(0, offset)
            pages.append(len(text.encode("utf-8")))
            offset = json.loads(text)["next_offset"]
        self.assertLessEqual(max(pages), self.h.MAX_TOOL_CHARS)
        self.assertLessEqual(len(pages), 5)
        self.assertTrue(all(size > 0.9 * self.h.MAX_TOOL_CHARS for size in pages[:-1]))

    def paging_reviewer(self, requests, summaries):
        """A model that pages through record 0 and passes once it has read every page."""
        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                summaries.append(len(messages[0]["content"]))
                return self.h.Reply("SUMMARY: record 0 is being read page by page.", [])
            requests.append((messages, self.h.prompt_size(messages, tools)))
            last = messages[-1]
            offset = 0
            if last["role"] == "tool":
                offset = json.loads(last["content"])["next_offset"]
                if offset is None:
                    return self.h.Reply("PASS", [])
            call = {"id": f"page{len(requests)}", "name": "read_evidence",
                    "arguments": json.dumps({"index": 0, "offset": offset})}
            return self.h.Reply("", [call])
        return model

    def test_every_page_reaches_the_reviewer_at_xhigh_and_max(self):
        rows = [{"agent": "main", "tool": "load_skill", "arguments": '{"name":"arithmetic"}',
                 "result": "Use demo__add for every sum. " * 700}]
        rows += [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                  "result": "line of text\n" * 150} for n in range(60)]
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                self.budget.observations = [dict(row) for row in rows]
                requests, summaries = [], []
                with patch.object(self.h, "call_model", side_effect=self.paging_reviewer(requests, summaries)):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                limit = self.h.CONTEXT_WINDOW - self.h.budgets(self.h.EFFORTS[effort])[0] - 4096
                self.assertEqual(verdict, "PASS")
                self.assertGreater(len(requests), 3)
                self.assertTrue(all(size <= limit for _, size in requests))
                self.assertTrue(all(messages[-1]["role"] == "tool" for messages, _ in requests[1:]),
                                "a page was folded into a summary before the reviewer saw it")

    def test_one_long_record_is_read_well_within_the_reviewer_step_limit(self):
        self.budget.observations = [{"agent": "main", "tool": "load_skill", "arguments": '{"name":"arithmetic"}',
                                     "result": "Use demo__add for every sum. " * 700}]
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                requests, summaries = [], []
                with patch.object(self.h, "call_model", side_effect=self.paging_reviewer(requests, summaries)):
                    verdict = self.h.review("T" * 1000, "A" * 2000, effort)
                self.assertEqual(verdict, "PASS")
                self.assertLess(len(requests), 20)             # one read per turn gets the whole room

    def test_summary_keeps_as_much_as_fits_beside_the_newest_exchange(self):
        turns = [{"role": "assistant", "content": None, "reasoning": "weighing it " * 700, "tool_calls": [
                     {"id": "c0", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": "c0", "content": "result " + "x" * 3000}]
        earlier = "EARLIER: the build passed on the second try. " * 110
        with patch.object(self.h, "CONTEXT_WINDOW", 16384), patch.object(
                self.h, "call_model", side_effect=AssertionError("the newest results must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", earlier, turns, "", [], 2048, 100000)
        limit = 16384 - 2048 - 4096
        self.assertEqual(messages[-1]["content"], turns[-1]["content"])
        self.assertGreater(len(summary.encode("utf-8")), self.h.SUMMARY_FLOOR + 500)   # more than the floor fits
        longer = self.h.clip_bytes(earlier, len(summary.encode("utf-8")) + 64)
        self.assertGreater(self.h.prompt_size(self.h.build_messages("system", "task", longer, kept, ""), []), limit)
        self.assertLessEqual(self.h.prompt_size(messages, []), limit)

    def test_newest_results_are_kept_even_when_no_summary_fits_beside_them(self):
        calls = [{"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for n in range(3)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": f"result {n} " + "x" * 5990}
                  for n in range(3)]
        with patch.object(self.h, "CONTEXT_WINDOW", 16384), patch.object(self.h, "SUMMARY_FLOOR", 10 ** 6), \
                patch.object(self.h, "call_model", side_effect=AssertionError("the newest results must not be folded")):
            messages, kept, summary = self.h.prepare_context(
                "system", "task", "EARLIER: " + "z" * 20000, turns, "", [], 2048, 100000)
        self.assertEqual([m["tool_call_id"] for m in messages if m["role"] == "tool"], ["c0", "c1", "c2"])
        self.assertLessEqual(self.h.prompt_size(messages, []), 16384 - 2048 - 4096)

    def test_review_that_cannot_fit_fails_instead_of_aborting_the_run(self):
        with patch.object(self.h, "call_model", side_effect=AssertionError("must not be called")), \
                patch.object(self.h, "trace") as traced:
            verdict = self.h.review("T" * 20000, "answer", "max")
        self.assertTrue(verdict.startswith("FAIL\nThe task, the answer and the evidence summary do not fit"))
        traced.assert_called_once_with("context_limit", agent="reviewer")     # what evals count, not the text

    def test_failed_flag_covers_commands_that_exited_non_zero(self):
        entry = self.h.evidence_entry
        row = {"agent": "worker", "tool": "run_shell", "arguments": "{}"}
        self.assertTrue(entry(0, row | {"result": "exit=1\n3 failed"}, 0)["failed"])
        self.assertTrue(entry(0, row | {"result": "exit=none after 0s\ncannot start"}, 0)["failed"])
        self.assertTrue(entry(0, row | {"result": "exit=2 after 4s\nusage"}, 0)["failed"])
        self.assertFalse(entry(0, row | {"result": "exit=0 after 2s\nall passed"}, 0)["failed"])
        self.assertFalse(entry(0, row | {"result": "exit=0\n"}, 0)["failed"])

    def test_compaction_keeps_the_newest_tool_result_it_has_not_shown(self):
        for size in (3000, 6000):                      # fits beside the summary, or only once it is shortened
            with self.subTest(result_bytes=size):
                turns = []
                for n in range(6):
                    turns += [{"role": "assistant", "content": None, "tool_calls": [
                                  {"id": f"c{n}", "type": "function",
                                   "function": {"name": "read_file", "arguments": "{}"}}]},
                              {"role": "tool", "tool_call_id": f"c{n}", "content": f"result {n} " + "x" * size}]
                with patch.object(self.h, "CONTEXT_WINDOW", 16384), patch.object(
                        self.h, "call_model", return_value=self.h.Reply("S" * 5000, [])):
                    messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
                self.assertEqual(messages[-1]["content"], turns[-1]["content"])
                self.assertLessEqual(self.h.prompt_size(messages, []), 16384 - 2048 - 4096)

    def test_three_parallel_page_reads_reach_the_reviewer_whole(self):
        cuts = self.result_cuts()
        rows = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                 "result": f"record {n} " + "x" * 5900} for n in range(3)]
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                self.budget.observations = [dict(row) for row in rows]
                requests = []

                def model(messages, tools, max_tokens=4096, extras=None):
                    if messages[0]["content"].startswith("Summarise this agent transcript"):
                        return self.h.Reply("SUMMARY: pages were read.", [])
                    requests.append((messages, self.h.prompt_size(messages, tools)))
                    if messages[-1]["role"] == "tool":
                        return self.h.Reply("PASS", [])
                    return self.h.Reply("", [{"id": f"call_{n}", "name": "read_evidence",
                                              "arguments": json.dumps({"index": n, "offset": 0})}
                                             for n in range(3)])
                with patch.object(self.h, "call_model", side_effect=model):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                limit = self.h.CONTEXT_WINDOW - self.h.budgets(self.h.EFFORTS[effort])[0] - 4096
                self.assertEqual(verdict, "PASS")
                messages, size = requests[-1]
                pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                self.assertEqual([page["index"] for page in pages], [0, 1, 2])
                self.assertTrue(all(page["content"] for page in pages))
                self.assertLessEqual(size, limit)
                self.assertEqual(cuts, [])

    def test_three_parallel_pages_fit_beside_the_summary_of_earlier_pages(self):
        cuts = self.result_cuts()
        rows = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                 "result": f"record {n} " + "x" * 5900} for n in range(9)]
        for effort, text in [(e, t) for e in ("xhigh", "max") for t in ("pages already read. ", "\u5df2\u8bfb\u9875\u9762\u3002")]:
            with self.subTest(effort=effort, summary=text):
                self.budget.observations = [dict(row) for row in rows]
                requests, state = [], {"next": 0}

                def model(messages, tools, max_tokens=4096, extras=None, text=text):
                    if messages[0]["content"].startswith("Summarise this agent transcript"):
                        return self.h.Reply("SUMMARY: " + text * 100, [])
                    requests.append(messages)
                    if state["next"] >= len(rows):
                        return self.h.Reply("PASS", [])
                    first = state["next"]
                    state["next"] += 3
                    return self.h.Reply("", [{"id": f"call_{n}", "name": "read_evidence",
                                              "arguments": json.dumps({"index": n, "offset": 0})}
                                             for n in range(first, first + 3)])
                with patch.object(self.h, "call_model", side_effect=model):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                self.assertEqual(verdict, "PASS")
                summarised = [m for m in requests if "[Summary of your earlier work]" in m[1]["content"]]
                self.assertTrue(summarised)                   # earlier pages were folded at least once
                for messages in summarised:
                    pages = [m["content"] for m in messages if m["role"] == "tool"]
                    self.assertEqual(len(pages), 3)
                    self.assertTrue(all("[context clipped]" not in page for page in pages),
                                    "pages were cut to make room for the summary")
                self.assertEqual(cuts, [], "pages were cut to make room for the summary")

    def test_kept_reasoning_is_shortened_before_a_page_is_folded(self):
        cuts = self.result_cuts()
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}",
                                     "result": "line of text\n" * 600}]
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                requests, summaries = [], []
                paging = self.paging_reviewer(requests, summaries)

                def reasoning_model(*args, **kwargs):
                    reply = paging(*args, **kwargs)
                    reply.thought = "weighing the evidence " * 450         # about 10 KB per turn
                    return reply
                with patch.object(self.h, "KEEP_REASONING", True), patch.object(
                        self.h, "call_model", side_effect=reasoning_model):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                limit = self.h.CONTEXT_WINDOW - self.h.budgets(self.h.EFFORTS[effort])[0] - 4096
                self.assertEqual(verdict, "PASS")
                self.assertGreater(len(requests), 2)
                self.assertTrue(all(size <= limit for _, size in requests))
                self.assertTrue(all(messages[-1]["role"] == "tool" and "[context clipped]" not in messages[-1]["content"]
                                    for messages, _ in requests[1:]),
                                "a page was folded or cut before the reviewer saw it")
                carried = ["[Summary of your earlier work]\nSUMMARY: record 0" in messages[1]["content"]
                           for messages, _ in requests]
                first = carried.index(True) if True in carried else len(carried)
                self.assertTrue(summaries and first < len(carried) and all(carried[first:]),
                                "the summary of the pages already read was erased")
                self.assertEqual(cuts, [], "a page was cut although the reasoning could give way")

    def test_non_ascii_evidence_reaches_the_reviewer_as_text_escaped_once(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": '{"path": "笔记.txt"}',
                                     "result": "中文证据 " * 50}]
        self.enable_evidence()
        page = self.h.read_evidence(0, 0)
        self.assertIn("中文证据", page)
        self.assertNotIn("\\u4e2d", page)
        self.assertEqual(json.loads(json.loads(page)["content"]), self.budget.observations[0])
        self.assertIn("笔记.txt", self.h.list_evidence(0))
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.h.review("review fixture", "answer", "xhigh")
        self.assertIn("中文证据", agent.call_args.args[0])

    def test_summary_of_earlier_work_survives_shortening_the_newest_exchange(self):
        calls = [{"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for n in range(5)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": f"result {n} " + "x" * 5990}
                  for n in range(5)]
        earlier = "EARLIER: pytest skipped test_unicode. " * 60
        with patch.object(self.h, "CONTEXT_WINDOW", 16384), patch.object(
                self.h, "call_model", side_effect=AssertionError("the newest results must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", earlier, turns, "", [], 2048, 100000)
        self.assertTrue(summary.startswith("EARLIER: pytest skipped test_unicode."))
        self.assertGreaterEqual(len(summary.encode("utf-8")), 1400)
        self.assertIn("EARLIER: pytest skipped test_unicode.", messages[1]["content"])
        self.assertEqual(len([m for m in messages if m["role"] == "tool"]), 5)
        longer = self.h.clip_bytes(earlier, len(summary.encode("utf-8")) + 64)   # the summary kept is the longest that fits
        self.assertGreater(self.h.prompt_size(self.h.build_messages("system", "task", longer, kept, ""), []),
                           16384 - 2048 - 4096)
        self.assertLessEqual(self.h.prompt_size(messages, []), 16384 - 2048 - 4096)

    def test_a_turn_with_many_parallel_results_is_kept_whole_when_it_fits(self):
        older = []
        for n in range(6):
            older += [{"role": "assistant", "content": None, "tool_calls": [
                          {"id": f"o{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                      {"role": "tool", "tool_call_id": f"o{n}", "content": f"older {n} " + "y" * 3000}]
        calls = [{"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for n in range(10)]
        newest = [{"role": "assistant", "content": None, "tool_calls": calls}]
        newest += [{"role": "tool", "tool_call_id": f"c{n}", "content": f"result {n} " + "x" * 1500}
                   for n in range(10)]
        with patch.object(self.h, "CONTEXT_WINDOW", 32768), patch.object(
                self.h, "call_model", return_value=self.h.Reply("SUMMARY: the older reads.", [])):
            messages, kept, summary = self.h.prepare_context("system", "task", "", older + newest, "", [], 4096, 100000)
        results = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [f"c{n}" for n in range(10)])
        self.assertTrue(all("[context clipped]" not in m["content"] for m in results))
        self.assertEqual(summary, "SUMMARY: the older reads.")

    def test_newest_results_too_big_together_are_shortened_not_folded(self):
        calls = [{"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for n in range(5)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": f"result {n} " + "x" * 5990}
                  for n in range(5)]
        with patch.object(self.h, "CONTEXT_WINDOW", 16384), patch.object(
                self.h, "call_model", side_effect=AssertionError("the newest results must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        results = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [f"c{n}" for n in range(5)])
        self.assertTrue(all(m["content"].startswith(f"result {n} ") and "[context clipped]" in m["content"]
                            for n, m in enumerate(results)))
        self.assertLessEqual(self.h.prompt_size(messages, []), 16384 - 2048 - 4096)

    def test_parallel_reads_beside_a_long_brief_at_max_each_get_a_third(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": f"record {n} " + "x" * 6000} for n in range(3)]
        requests = []

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: pages already read.", [])
            requests.append(messages)
            if messages[-1]["role"] == "tool":
                return self.h.Reply("PASS", [])
            return self.h.Reply("", [{"id": f"call_{n}", "name": "read_evidence",
                                      "arguments": json.dumps({"index": n, "offset": 0})} for n in range(3)])
        with patch.object(self.h, "call_model", side_effect=model):
            verdict = self.h.review("T" * 2000, "A" * 3000, "max")
        self.assertEqual(verdict, "PASS")
        pages = [json.loads(m["content"]) for m in requests[-1] if m["role"] == "tool"]
        self.assertEqual([page["index"] for page in pages], [0, 1, 2])
        self.assertTrue(all(len(page["content"]) >= 300 for page in pages), [len(p["content"]) for p in pages])

    def test_a_think_call_beside_each_read_stays_whole_and_costs_its_record_no_request(self):
        # The thought frees less than the page beside it shows, so it stays whole. Each read was sized
        # beside the thought's start and end, and a page with no room beside all of it loses its end
        # (at max, three of the six), never its middle: the record reads in as many requests as beside
        # no words.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}",
                                     "result": "line of text\n" * 900}]
        thought = "Checking whether the record shows the tests ran. " * 8
        for effort, fewest in (("xhigh", 4), ("max", 7)):
            with self.subTest(effort=effort):
                requests = []

                def model(messages, tools, max_tokens=4096, extras=None):
                    if messages[0]["content"].startswith("Summarise this agent transcript"):
                        return self.h.Reply("SUMMARY: " + "record 0 is being read page by page. " * 60, [])
                    requests.append(messages)
                    offset = 0
                    if messages[-1]["role"] == "tool":
                        offset = json.loads(messages[-1]["content"])["next_offset"]
                        if offset is None:
                            return self.h.Reply("PASS", [])
                    step = len(requests)
                    return self.h.Reply("Next page.", [
                        {"id": f"think{step}", "name": "think", "arguments": json.dumps({"thought": thought})},
                        {"id": f"read{step}", "name": "read_evidence",
                         "arguments": json.dumps({"index": 0, "offset": offset})}])
                with patch.object(self.h, "call_model", side_effect=model):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                self.assertEqual(verdict, "PASS")
                pages = [m["content"] for messages in requests for m in messages[-1:] if m["role"] == "tool"]
                self.assertTrue(pages and all("[context clipped]" not in page for page in pages))
                kept = {json.loads(c["function"]["arguments"])["thought"] for messages in requests for m in messages
                        if m["role"] == "assistant" for c in m.get("tool_calls") or [] if c["function"]["name"] == "think"}
                self.assertEqual(kept, {thought})
                self.assertEqual(len(requests), fewest)

    def test_compaction_shows_a_reviewers_summariser_whole_results_and_others_1500_bytes(self):
        turns = [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "c0", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
                 {"role": "tool", "tool_call_id": "c0", "content": "start " + "x" * 5000 + " end"}]
        prompts = []

        def summariser(messages, tools, max_tokens=4096, extras=None):
            prompts.append(messages[0]["content"])
            return self.h.Reply("SUMMARY", [])
        with patch.object(self.h, "call_model", side_effect=summariser):
            token = self.h.EVIDENCE_PAGE.set((4000, 1333))         # during a review
            try:
                self.h.compact(turns, "", keep_recent=0)
            finally:
                self.h.EVIDENCE_PAGE.reset(token)
            self.h.compact(turns, "", keep_recent=0)             # the main agent
        self.assertIn("x" * 5000 + " end", prompts[0])
        self.assertNotIn("x" * 5000, prompts[1])

    def result_cuts(self):
        """Every time fit_exchange shortens tool results to fit; a lossless page cut leaves no marker."""
        cuts, real = [], self.h.trace

        def spy(kind, **data):
            if kind == "context_fitted" and data.get("part") == "results":
                cuts.append(data)
            return real(kind, **data)
        self.enterContext(patch.object(self.h, "trace", side_effect=spy))
        return cuts

    def test_a_shortened_evidence_page_loses_its_end_not_its_middle(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}",
                                     "result": "".join(f"line {n}\n" for n in range(1500))}]
        self.enable_evidence()
        full = self.h.read_evidence(0, 0)
        turns = [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "r0", "type": "function",
                      "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}}]},
                 {"role": "tool", "tool_call_id": "r0", "content": full}]
        with patch.object(self.h, "CONTEXT_WINDOW", 10144), patch.object(
                self.h, "call_model", side_effect=AssertionError("the page must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        page, original = json.loads(messages[-1]["content"]), json.loads(full)
        self.assertLess(len(page["content"]), len(original["content"]))
        self.assertTrue(original["content"].startswith(page["content"]))
        self.assertEqual(page["next_offset"], page["offset"] + len(page["content"]))
        self.assertLessEqual(self.h.prompt_size(messages, []), 10144 - 2048 - 4096)

    def test_a_workspace_read_beside_each_page_skips_no_evidence(self):
        cuts = self.result_cuts()
        record = {"agent": "worker", "tool": "run_shell", "arguments": "{}",
                  "result": "".join(f"tests/test_{n}.py passed\n" for n in range(800))
                            .replace("tests/test_400.py passed", "tests/test_400.py FAILED")}
        self.budget.observations = [record]
        workspace = Path(self.h.WORKSPACE)
        for n in range(60):
            (workspace / "notes").mkdir(parents=True, exist_ok=True)
            (workspace / "notes" / f"n{n}.txt").write_text("note " * 200, encoding="utf-8")
        for effort in ("xhigh", "max"):
            with self.subTest(effort=effort):
                seen = {}

                def model(messages, tools, max_tokens=4096, extras=None):
                    if messages[0]["content"].startswith("Summarise this agent transcript"):
                        return self.h.Reply("SUMMARY: " + "the record is being read page by page. " * 50, [])
                    offset = 0
                    pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool"
                             and m["content"].startswith('{"index"')]
                    if pages:
                        seen[pages[-1]["offset"]] = pages[-1]["content"]
                        offset = pages[-1]["next_offset"]
                        if offset is None:
                            return self.h.Reply("PASS", [])
                    step = len(seen)
                    return self.h.Reply("", [
                        {"id": f"read{step}", "name": "read_evidence",
                         "arguments": json.dumps({"index": 0, "offset": offset})},
                        {"id": f"file{step}", "name": "read_file",
                         "arguments": json.dumps({"path": f"notes/n{step}.txt"})}])
                with patch.object(self.h, "call_model", side_effect=model):
                    verdict = self.h.review("T" * 1000, "A" * 600, effort)
                self.assertEqual(verdict, "PASS")
                text, offset = "", 0
                while offset in seen and seen[offset]:
                    text, offset = text + seen[offset], offset + len(seen[offset])
                self.assertEqual(text, self.h.json_text(record))         # every character was shown
                self.assertIn("tests/test_400.py FAILED", text)
                self.assertEqual(cuts, [], "a page was cut: the file read was not given its share")

    def follow_the_record(self, first_turn, marker="FAILED"):
        """A reviewer that follows next_offset exactly, rereads a page that had no room, and, as a
        summary would let it, moves on past a page it never got back. FAIL if it saw the marker."""
        state = self.reread = {"next": 0, "saw": False, "turn": 0, "asked": None, "rereads": 0}

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: the first page of record 0 was read.", [])
            state["turn"] += 1
            last = [m for m in messages if m["role"] == "tool"]
            pages = [json.loads(m["content"]) for m in last if m["content"].startswith('{"index"')]
            if state["turn"] > 1:
                if pages and pages[-1]["offset"] == state["asked"]:
                    state["saw"] = state["saw"] or marker in pages[-1]["content"]
                    state["next"] = pages[-1]["next_offset"]
                elif any(m["content"].startswith(self.h.NO_ROOM) for m in last):
                    state["next"] = state["asked"]               # no room: read it again on its own
                    state["rereads"] += 1
                else:
                    state["next"] = state["asked"] + 400         # never came back: move on
                if state["next"] is None:
                    return self.h.Reply("FAIL" if state["saw"] else "PASS", [])
            state["asked"] = state["next"]
            read = {"id": f"read{state['turn']}", "name": "read_evidence",
                    "arguments": json.dumps({"index": 0, "offset": state["next"]})}
            return self.h.Reply("", ([read] + first_turn) if state["turn"] == 1 else [read])
        return model

    def failing_record(self):
        lines = [f"tests/test_{n}.py passed" for n in range(400)]
        lines[6] = "tests/test_6.py FAILED"
        return {"agent": "worker", "tool": "run_shell", "arguments": "{}", "result": "\n".join(lines)}

    def test_a_page_beside_many_file_reads_is_never_folded_unseen(self):
        self.budget.observations = [self.failing_record()]
        workspace = Path(self.h.WORKSPACE) / "src"
        workspace.mkdir(parents=True, exist_ok=True)
        for n in range(9):
            (workspace / f"m{n}.py").write_text("x = 1  # filler\n" * 58, encoding="utf-8")
        files = [{"id": f"file{n}", "name": "read_file", "arguments": json.dumps({"path": f"src/m{n}.py"})}
                 for n in range(9)]
        with patch.object(self.h, "call_model", side_effect=self.follow_the_record(files)):
            verdict = self.h.review("T" * 2000, "A" * 3000, "max")
        self.assertEqual(verdict, "FAIL")

    def test_a_long_think_beside_a_read_gives_way_before_the_page_is_folded(self):
        self.budget.observations = [self.failing_record()]
        think = [{"id": "think1", "name": "think", "arguments": json.dumps({"thought": "Weighing the evidence. " * 125})}]
        with patch.object(self.h, "call_model", side_effect=self.follow_the_record(think)):
            verdict = self.h.review("T" * 2000, "A" * 3000, "max")
        self.assertEqual(verdict, "FAIL")
        self.assertEqual(self.reread["rereads"], 0)          # the thought gave way, not the page

    def test_a_small_call_beside_each_read_costs_few_extra_steps(self):
        self.budget.observations = [{"agent": "main", "tool": "load_skill", "arguments": '{"name":"arithmetic"}',
                                     "result": "Use demo__add for every sum. " * 700}]
        counts = {}
        for beside in (False, True):
            requests = []

            def model(messages, tools, max_tokens=4096, extras=None, beside=beside):
                if messages[0]["content"].startswith("Summarise this agent transcript"):
                    return self.h.Reply("SUMMARY: record 0 is being read page by page.", [])
                requests.append(messages)
                offset = 0
                pages = [json.loads(m["content"]) for m in messages[-2:] if m["role"] == "tool"
                         and m["content"].startswith('{"index"')]
                if pages:
                    offset = pages[-1]["next_offset"]
                    if offset is None:
                        return self.h.Reply("PASS", [])
                calls = [{"id": f"read{len(requests)}", "name": "read_evidence",
                          "arguments": json.dumps({"index": 0, "offset": offset})}]
                if beside:
                    calls.append({"id": f"dir{len(requests)}", "name": "list_dir",
                                  "arguments": json.dumps({"path": f"src{len(requests) % 2}"})})
                return self.h.Reply("", calls)
            with patch.object(self.h, "call_model", side_effect=model):
                self.assertEqual(self.h.review("T" * 1000, "A" * 600, "max"), "PASS")
            counts[beside] = len(requests)
        self.assertLessEqual(counts[True], counts[False] + 2, counts)

    def test_a_shortened_index_page_loses_its_last_entries(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": f"result {n}"} for n in range(40)]
        self.enable_evidence()
        full = self.h.list_evidence(0)
        turns = [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "l0", "type": "function", "function": {"name": "list_evidence", "arguments": '{"offset": 0}'}}]},
                 {"role": "tool", "tool_call_id": "l0", "content": full}]
        with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + 1800), patch.object(
                self.h, "call_model", side_effect=AssertionError("the index must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        page, original = json.loads(messages[-1]["content"]), json.loads(full)
        self.assertLess(len(page["items"]), len(original["items"]))
        self.assertEqual(page["items"], original["items"][:len(page["items"])])
        self.assertEqual(page["next_offset"], original["items"][0]["index"] + len(page["items"]))

    def test_a_repeated_call_id_still_shortens_the_evidence_page_at_its_end(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}",
                                     "result": "".join(f"line {n}\n" for n in range(1500))}]
        self.enable_evidence()
        full = self.h.read_evidence(0, 0)
        turns = [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "x", "type": "function", "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}},
                     {"id": "x", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a"}'}}]},
                 {"role": "tool", "tool_call_id": "x", "content": full},
                 {"role": "tool", "tool_call_id": "x", "content": "ERROR: no file a"}]
        with patch.object(self.h, "CONTEXT_WINDOW", 10144), patch.object(
                self.h, "call_model", side_effect=AssertionError("the page must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        page = json.loads(messages[-2]["content"])
        self.assertEqual(page["next_offset"], page["offset"] + len(page["content"]))
        self.assertTrue(json.loads(full)["content"].startswith(page["content"]))

    def test_a_third_is_capped_at_the_tool_limit(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 100}]
        with patch.object(self.h, "CONTEXT_WINDOW", 262144), patch.object(
                self.h, "run_agent", side_effect=lambda *a, **k: str(self.h.EVIDENCE_PAGE.get())) as agent:
            pages = self.h.review("task", "answer", "xhigh")
        self.assertLessEqual(eval(pages)[1], self.h.MAX_TOOL_CHARS)

    def test_a_page_with_no_room_asks_to_be_read_again(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 3000}]
        self.enable_evidence()
        for tool, page in (("read_evidence", self.h.read_evidence(0, 0)), ("list_evidence", self.h.list_evidence(0))):
            with self.subTest(tool=tool):
                self.assertTrue(self.h.shorten_result(page, tool, 10).startswith(self.h.NO_ROOM))

    def exchange_with_a_page(self, *before):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}",
                                     "result": "".join(f"line {n}\n" for n in range(1500))}]
        self.enable_evidence()
        page = self.h.read_evidence(0, 0)
        calls = [c for c, _ in before] + [{"id": "r", "type": "function",
                                           "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}}]
        head = {"role": "assistant", "content": None, "tool_calls": calls}
        return head, [head] + [r for _, r in before] + [{"role": "tool", "tool_call_id": "r", "content": page}], page

    def request_size(self, turns):
        return self.h.prompt_size(self.h.build_messages("system", "task", "", turns, ""), [])

    def test_the_turns_own_words_give_way_before_its_page(self):
        think = {"id": "t", "type": "function",
                 "function": {"name": "think", "arguments": json.dumps({"thought": "w" * 8000})}}
        head, turns, page = self.exchange_with_a_page((think, {"role": "tool", "tool_call_id": "t", "content": "noted"}))
        head["content"] = "x" * 4000
        roomy = self.request_size([self.h.quieter(head)] + turns[1:])        # the page whole beside fewer words
        self.assertLess(roomy, self.request_size([head, turns[1], dict(turns[2], content="")]))
        with patch.object(self.h, "CONTEXT_WINDOW", roomy + 2048 + 4096), patch.object(
                self.h, "call_model", side_effect=AssertionError("the exchange must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        self.assertEqual(messages[-1]["content"], page)
        self.assertLess(len(messages[2]["tool_calls"][0]["function"]["arguments"]), 1000)

    def test_an_evidence_page_may_shrink_below_the_floor_other_results_keep(self):
        head, turns, page = self.exchange_with_a_page()
        bare = self.request_size([head, dict(turns[1], content="")])
        with patch.object(self.h, "CONTEXT_WINDOW", bare + 150 + 2048 + 4096), patch.object(
                self.h, "call_model", side_effect=AssertionError("the page must not be folded")):
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        shown = json.loads(messages[-1]["content"])
        self.assertTrue(shown["content"])                     # part of the record, not a request to read again
        self.assertEqual(shown["next_offset"], shown["offset"] + len(shown["content"]))

    def test_file_reads_beside_each_page_finish_well_within_the_step_limit(self):
        lines = [f"tests/test_{n}.py passed" for n in range(260)]
        lines[255] = "tests/test_255.py FAILED"
        self.budget.observations = [{"agent": "worker", "tool": "run_shell", "arguments": "{}", "result": "\n".join(lines)}]
        source = Path(self.h.WORKSPACE) / "lib"
        source.mkdir(parents=True, exist_ok=True)
        for n in range(150):
            (source / f"m{n}.py").write_text("value = 1  # filler line\n" * 41, encoding="utf-8")
        requests, state = [], {"next": 0, "saw": False, "file": 0}

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: the record is being read page by page.", [])
            requests.append(messages)
            pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool"
                     and m["content"].startswith('{"index"')]
            if pages:
                state["saw"] = state["saw"] or "FAILED" in pages[-1]["content"]
                state["next"] = pages[-1]["next_offset"]
                if state["next"] is None:
                    return self.h.Reply("FAIL" if state["saw"] else "PASS", [])
            calls = [{"id": f"read{len(requests)}", "name": "read_evidence",
                      "arguments": json.dumps({"index": 0, "offset": state["next"]})}]
            for _ in range(3):
                state["file"] += 1
                calls.append({"id": f"file{state['file']}", "name": "read_file",
                              "arguments": json.dumps({"path": f"lib/m{state['file']}.py"})})
            return self.h.Reply("", calls)
        with patch.object(self.h, "call_model", side_effect=model):
            verdict = self.h.review("T" * 900, "A" * 600, "max")
        self.assertEqual(verdict, "FAIL")
        self.assertLess(len(requests), 25)

    def test_a_crowded_turn_keeps_its_page_call_when_nothing_else_fits(self):
        self.budget.observations = [self.failing_record()]
        workspace = Path(self.h.WORKSPACE) / "crowd"
        workspace.mkdir(parents=True, exist_ok=True)
        for n in range(16):
            (workspace / f"m{n}.py").write_text("x = 1  # filler\n" * 58, encoding="utf-8")
        files = [{"id": f"file{n}", "name": "read_file", "arguments": json.dumps({"path": f"crowd/m{n}.py"})}
                 for n in range(16)]
        with patch.object(self.h, "call_model", side_effect=self.follow_the_record(files)):
            verdict = self.h.review("T" * 2000, "A" * 3000, "max")
        self.assertEqual(verdict, "FAIL")

    def test_an_evidence_page_can_be_read_again_more_than_twice(self):
        self.enable_evidence()
        seen = Counter()
        call = {"name": "read_evidence", "arguments": json.dumps({"index": 0, "offset": 0})}
        results = [self.h.execute(call, self.h.REGISTRY, seen) for _ in range(4)]
        self.assertTrue(all(r.startswith('{"index"') for r in results), [r[:60] for r in results])

    def test_another_agents_turn_is_folded_not_answered_with_notes(self):
        calls = [{"id": "e", "type": "function", "function": {"name": "list_evidence", "arguments": '{"offset": 0}'}}]
        calls += [{"id": f"c{n}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}} for n in range(30)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls},
                 {"role": "tool", "tool_call_id": "e", "content": "ERROR: runtime evidence is available only during independent review"}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": "y" * 3000} for n in range(30)]
        self.assertIsNone(self.h.EVIDENCE_PAGE.get())
        with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + 3000), patch.object(
                self.h, "call_model", return_value=self.h.Reply("SUMMARY: thirty files were read.", [])) as summariser:
            messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        self.assertTrue(summariser.called)
        self.assertFalse(any(self.h.NO_ROOM in str(m.get("content")) for m in messages))

    def test_a_short_evidence_error_stays_whole_when_its_turn_is_cut(self):
        error = "ERROR: index must identify a retained observation"
        for bound in (0, 50, 120):
            with self.subTest(bound=bound):
                self.assertEqual(self.h.shorten_result(error, "read_evidence", bound), error)

    def test_quieter_leaves_a_thought_it_cannot_clip_as_it_is(self):
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": '{"thought": "\\ud83d' + "w" * 600 + '"}'}}
        head = {"role": "assistant", "content": "z" * 600, "tool_calls": [think]}
        quiet = self.h.quieter(head)
        self.assertEqual(quiet["tool_calls"][0], think)
        self.assertLess(len(quiet["content"]), 300)
        self.assertEqual(self.h.quieter(head, as_written=False)["tool_calls"][0], think)   # where the results find no room too
        text = "\ud800" + "z" * 600                                                       # and a text it cannot clip
        self.assertEqual(self.h.quieter(dict(head, content=text))["content"], text)

    def nested_too_deep(self):
        """json.loads as a small stack runs it, Windows' for one: arguments nested deep raise
        RecursionError, where a larger stack parses them and then fails with ValueError."""
        loads = json.loads

        def parse(text, *args, **kwargs):
            if isinstance(text, str) and text.startswith("[" * 1000):
                raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")
            return loads(text, *args, **kwargs)
        return patch.object(json, "loads", parse)

    def test_quieter_cuts_a_thought_nested_too_deep_to_parse_as_text(self):
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": "[" * 20000}}
        with self.nested_too_deep():
            quiet = self.h.quieter({"role": "assistant", "content": None, "tool_calls": [think]})
        self.assertEqual(json.loads(quiet["tool_calls"][0]["function"]["arguments"]),
                         {"thought": self.h.clip_bytes("[" * 20000, 200)})

    def test_quieter_cuts_a_think_calls_thought_and_leaves_the_rest_as_the_model_wrote_it(self):
        # A call without a thought, or with one short enough, is left as it is, and a call whose
        # thought is cut keeps its other arguments. The thought is written as the model sent it, its
        # characters escaped once: written as \u escapes, they would be escaped again in the request.
        thought = "正在检查这一页的测试结果。" * 60
        arguments = ['{"thoughts": "' + "w" * 3000 + '"}', '{"thought":"short"}',
                     json.dumps({"thought": thought, "step": 3}, ensure_ascii=False)]
        head = {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"t{n}", "type": "function", "function": {"name": "think", "arguments": text}} for n, text in enumerate(arguments)]}
        quiet = self.h.quieter(head)
        self.assertEqual(quiet["tool_calls"][:2], head["tool_calls"][:2])
        cut = quiet["tool_calls"][2]["function"]["arguments"]
        self.assertEqual(json.loads(cut), {"thought": self.h.clip_bytes(thought, 200), "step": 3})
        self.assertEqual(cut, self.h.json_text(json.loads(cut)))
        self.assertEqual(self.h.quieter(head, 10 ** 6), head)
        limited = self.h.quieter(head, 1000)["tool_calls"][2]["function"]["arguments"]
        self.assertEqual(json.loads(limited)["thought"], self.h.clip_bytes(thought, 1000))   # a limit in bytes

    def test_quieter_cuts_arguments_that_hold_no_object_as_text(self):
        # Arguments cut off by the token limit, plain text or a JSON string hold no object: the call
        # is cut as text, its thought being all its arguments.
        text = "I should check the next page before I answer. " * 12
        for case, arguments in (("cut off", json.dumps({"thought": text})[:-40]), ("plain text", text),
                                ("a JSON string", json.dumps(text))):
            with self.subTest(case=case):
                think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": arguments}}
                quiet = self.h.quieter({"role": "assistant", "content": None, "tool_calls": [think]})
                self.assertEqual(json.loads(quiet["tool_calls"][0]["function"]["arguments"]),
                                 {"thought": self.h.clip_bytes(arguments, 200)})

    def test_quieter_cuts_a_thought_alone_where_its_other_arguments_cannot_be_written_again(self):
        # On Python 3.14 json.dumps needs more stack than json.loads, so arguments nested deep enough
        # parse and then cannot be written again. The cut call is then its thought alone, written as
        # any other, rather than raise.
        thought = "Prüfe die nächste Seite. " * 30
        think = {"id": "t", "type": "function", "function": {
            "name": "think", "arguments": json.dumps({"thought": thought, "plan": {"step": 1}})}}
        dumps = json.dumps

        def write(value, *args, **kwargs):
            if isinstance(value, dict) and "plan" in value:
                raise RecursionError("maximum recursion depth exceeded while encoding a JSON object")
            return dumps(value, *args, **kwargs)
        for limit in (200, 300):
            with self.subTest(limit=limit):
                with patch.object(json, "dumps", write):
                    quiet = self.h.quieter({"role": "assistant", "content": None, "tool_calls": [think]}, limit)
                self.assertEqual(quiet["tool_calls"][0]["function"]["arguments"],
                                 self.h.json_text({"thought": self.h.clip_bytes(thought, limit)}))

    def odd_think_calls(self):
        """Odd think calls as the model wrote them, each with the call written as its thought alone: a
        misnamed key or another key, which the tool's schema does not allow, or long padding, which it does."""
        thought = (WORDS * 60)[:3000]
        return (("misnamed key", json.dumps({"thoughts": thought}), '{"thought": ""}'),
                ("another key", json.dumps({"thought": "check it", "plan": thought}), '{"thought": "check it"}'),
                ("padding", '{"thought": "prüfe es"' + " " * 3000 + "}", '{"thought": "prüfe es"}'))

    def test_an_odd_think_call_still_gives_way_where_the_results_find_no_room_beside_the_whole_words(self):
        # Another agent's turn: three file reads beside an odd think call. No cut of the results fits
        # beside the whole words, so the words go to their start and end, each think call its thought
        # alone, as before. Kept as the model wrote it, the call left no room for any cut of the
        # results, and the exchange was folded.
        h = self.h
        listing = "".join(f"src/module_{n:04d}.py: def handler_{n}(request): return respond(request)\n" for n in range(50))[:3000]
        for case, arguments, written in self.odd_think_calls():
            with self.subTest(case=case):
                head = {"role": "assistant", "content": (WORDS * 20)[:1000], "tool_calls": [
                    {"id": "t", "type": "function", "function": {"name": "think", "arguments": arguments}}] + [
                    {"id": f"f{n}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"m{n}.py"})}}
                    for n in range(3)]}
                turns = [head, {"role": "tool", "tool_call_id": "t", "content": "noted"}] + [
                    {"role": "tool", "tool_call_id": f"f{n}", "content": listing} for n in range(3)]
                fitted = h.fit_exchange(turns, lambda turn: h.prompt_size(turn, []) <= 3000)
                self.assertIsNotNone(fitted)
                self.assertEqual(fitted[0]["tool_calls"][0]["function"]["arguments"], written)

    def test_a_reviewer_turn_with_no_room_keeps_its_calls_beside_an_odd_think_call(self):
        # Three reads and six directory listings beside an odd think call. No cut of the results fits
        # even beside the words' start and end, so the turn keeps its calls and notes its results, each
        # think call its thought alone, as before. Kept as the model wrote it, the call left no room for
        # the notes, and the turn kept only its reads.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(3)]
        self.enable_evidence()
        for case, arguments, written in self.odd_think_calls():
            with self.subTest(case=case):
                calls = [{"id": "t", "type": "function", "function": {"name": "think", "arguments": arguments}}]
                calls += [{"id": f"r{n}", "type": "function", "function": {
                    "name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(3)]
                calls += [{"id": f"d{n}", "type": "function", "function": {
                    "name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}} for n in range(6)]
                turns = [{"role": "assistant", "content": (WORDS * 20)[:1000], "tool_calls": calls},
                         {"role": "tool", "tool_call_id": "t", "content": "noted"}]
                turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": h.read_evidence(n, 0)} for n in range(3)]
                turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 333} for n in range(6)]
                parts = []
                token = h.EVIDENCE_PAGE.set((600, 512))
                try:
                    with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                        fitted = h.fit_exchange(turns, lambda turn: h.prompt_size(turn, []) <= 3000)
                finally:
                    h.EVIDENCE_PAGE.reset(token)
                self.assertEqual(parts, [{"part": "noted"}, {"part": "words", "bound": 200}])
                self.assertEqual([c["id"] for c in fitted[0]["tool_calls"]], [c["id"] for c in calls])
                self.assertEqual(fitted[0]["tool_calls"][0]["function"]["arguments"], written)

    def test_a_crowded_turns_words_give_way_beside_an_odd_think_call_left_as_written(self):
        # Twelve reads beside 4000 characters of text and a think call with a misnamed key. The text
        # gives way to the pages, and the call stays as the model wrote it, as it was measured, so
        # the turn fits.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(12)]
        self.enable_evidence()
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thoughts": (WORDS * 60)[:3000]})}}
        calls = [think] + [{"id": f"r{n}", "type": "function", "function": {
            "name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(12)]
        turns = [{"role": "assistant", "content": (WORDS * 60)[:4000], "tool_calls": calls},
                 {"role": "tool", "tool_call_id": "t", "content": "noted"}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": h.read_evidence(n, 0)} for n in range(12)]
        fits = lambda turn: h.prompt_size(turn, []) <= 12000                                  # noqa: E731
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertTrue(fits(fitted))
        self.assertLess(len(fitted[0]["content"]), 4000)
        self.assertEqual(fitted[0]["tool_calls"][0], think)

    def test_many_parallel_reads_alone_keep_the_calls_that_fit_and_name_the_rest(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(80))} for n in range(12)]
        self.enable_evidence()
        calls, results = [], []
        for n in range(12):
            calls.append({"id": f"r{n}", "type": "function",
                          "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}})
            results.append({"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)})
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}] + results
        token = self.h.EVIDENCE_PAGE.set((600, 512))                       # inside a review
        try:
            with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + 1500), patch.object(
                    self.h, "call_model", side_effect=AssertionError("unseen pages must not be folded")):
                messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        assistant = messages[2]
        shown = [m for m in messages[3:] if m["role"] == "tool"]
        self.assertTrue(0 < len(assistant["tool_calls"]) == len(shown) < 12)
        self.assertTrue(all(m["content"].startswith(self.h.NO_ROOM) or m["content"].startswith('{"index"') for m in shown))
        kept = {json.loads(c["function"]["arguments"])["index"] for c in assistant["tool_calls"]}
        dropped = [n for n in range(12) if n not in kept]
        first = shown[0]["content"]
        note = json.loads(first)["dropped"] if first.startswith("{") else first
        self.assertTrue(all(f"{n}:0" in note for n in dropped), note)

    def test_a_page_without_room_in_a_shared_review_turn_asks_to_be_read_again(self):
        self.enable_evidence()
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        turn = self.h.EVIDENCE_TURN.set((2, 0, ()))             # another read shares the turn
        try:
            with patch.object(self.h, "MAX_TOOL_CHARS", 40):
                self.assertTrue(self.h.list_evidence(0).startswith(self.h.NO_ROOM))
                self.assertTrue(self.h.read_evidence(0, 0).startswith(self.h.NO_ROOM))
        finally:
            self.h.EVIDENCE_TURN.reset(turn)
            self.h.EVIDENCE_PAGE.reset(token)

    def test_a_small_call_beside_parallel_reads_leaves_each_read_a_third(self):
        token = self.h.EVIDENCE_PAGE.set((1230, 512))
        turn = self.h.EVIDENCE_TURN.set((3, 300, (158,)))
        try:
            self.assertTrue(self.h.page_fits("a" * 498, "read_evidence"))
        finally:
            self.h.EVIDENCE_TURN.reset(turn)
            self.h.EVIDENCE_PAGE.reset(token)

    def test_small_calls_beside_each_read_are_charged_what_they_add(self):
        lines = [f"tests/test_{n}.py passed" for n in range(420)]
        lines[400] = "tests/test_400.py FAILED"
        self.budget.observations = [{"agent": "worker", "tool": "run_shell", "arguments": "{}", "result": "\n".join(lines)}]
        for n in range(8):
            (Path(self.h.WORKSPACE) / f"d{n}").mkdir(parents=True, exist_ok=True)
        requests, state = [], {"next": 0, "saw": False}

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: the record is being read page by page.", [])
            requests.append(messages)
            pages = [json.loads(m["content"]) for m in messages if m["role"] == "tool" and m["content"].startswith('{"index"')]
            if pages:
                state["saw"] = state["saw"] or "FAILED" in pages[-1]["content"]
                state["next"] = pages[-1]["next_offset"]
                if state["next"] is None:
                    return self.h.Reply("FAIL" if state["saw"] else "PASS", [])
            calls = [{"id": f"read{len(requests)}", "name": "read_evidence",
                      "arguments": json.dumps({"index": 0, "offset": state["next"]})}]
            calls += [{"id": f"dir{len(requests)}-{n}", "name": "list_dir",
                       "arguments": json.dumps({"path": f"d{n}/" + "./" * (len(requests) % 2)})} for n in range(8)]
            return self.h.Reply("", calls)
        with patch.object(self.h, "call_model", side_effect=model):
            verdict = self.h.review("T" * 1000, "A" * 600, "max")
        self.assertEqual(verdict, "FAIL")
        self.assertLess(len(requests), 12)

    def crowded_turn(self, reads, room, listings=(), others=0):
        """One reviewer turn of `reads` parallel page reads, index calls at `listings` and `others`
        directory listings, fitted to `room` characters: the calls kept, and the note naming the rest."""
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(reads)]
        self.enable_evidence()
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(reads)]
        calls += [{"id": f"l{n}", "type": "function",
                   "function": {"name": "list_evidence", "arguments": json.dumps({"offset": n})}} for n in listings]
        calls += [{"id": f"d{n}", "type": "function",
                   "function": {"name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}} for n in range(others)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)} for n in range(reads)]
        turns += [{"role": "tool", "tool_call_id": f"l{n}", "content": self.h.list_evidence(n)} for n in listings]
        turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 40} for n in range(others)]
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + room), patch.object(
                    self.h, "call_model", side_effect=AssertionError("unseen pages must not be folded")):
                messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        first = messages[3]["content"]
        return messages[2]["tool_calls"], json.loads(first)["dropped"] if first.startswith("{") else first

    def test_every_read_a_crowded_turn_drops_is_named(self):
        kept, note = self.crowded_turn(30, 2600)
        shown = {json.loads(c["function"]["arguments"])["index"] for c in kept}
        self.assertTrue(0 < len(shown) < 30)
        named = re.search(r"index:offset ([^;]*)", note).group(1).split(", ")
        self.assertCountEqual(named, [f"{n}:0" for n in range(30) if n not in shown])

    def test_a_crowded_turn_counts_every_call_it_drops_and_names_index_calls(self):
        kept, note = self.crowded_turn(30, 2600, listings=(0,), others=2)
        self.assertTrue(0 < len(kept) < 30)
        self.assertNotIn("list_evidence", json.dumps(kept))
        self.assertNotIn("list_dir", json.dumps(kept))
        self.assertEqual(re.search(r"(\d+) calls in this turn were dropped", note).group(1), str(33 - len(kept)))
        self.assertIn("; list_evidence at offset 0", note)

    def test_a_crowded_turn_is_fitted_in_few_tries(self):
        # The longest run of reads that fits is bisected, not searched one length at a time.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(120)]
        self.enable_evidence()
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(120)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)} for n in range(120)]
        tries, fitted_parts = [], []

        def fits(candidate):
            tries.append(len(candidate))
            return self.h.prompt_size(candidate, []) <= 12000
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "trace", side_effect=lambda event, **data: fitted_parts.append(data)
                              if event == "context_fitted" else None):
                fitted = self.h.fit_exchange(turns, fits)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        kept = len(fitted[0]["tool_calls"])
        self.assertEqual(kept, 43)                          # what 1d58dc2's scan of every length keeps here
        self.assertEqual(fitted_parts[-1], {"part": "evidence only", "kept": kept, "dropped": 120 - kept})
        for call, result in zip(fitted[0]["tool_calls"], fitted[1:], strict=True):
            index, page = json.loads(call["function"]["arguments"])["index"], json.loads(result["content"])
            self.assertEqual((result["tool_call_id"], page["index"]), (call["id"], index))
            self.assertTrue(page["content"] and self.h.json_text(self.budget.observations[index]).startswith(page["content"]))
        self.assertLess(len(tries), 300)

    def test_a_crowded_turn_of_index_calls_shows_pages_not_notes(self):
        # An index page is longer than the note that replaces it, so a run of notes can fit where a
        # run of pages cannot. Every result the last resort keeps as a page must be one, not only
        # the first.
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": json.dumps({"path": "a.txt"}),
                                     "result": "xx"}]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                      "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(30)]
        self.enable_evidence()
        calls = [{"id": "r", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": 0, "offset": 0})}}]
        calls += [{"id": f"l{n}", "type": "function",
                   "function": {"name": "list_evidence", "arguments": json.dumps({"offset": n})}} for n in range(3)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls},
                 {"role": "tool", "tool_call_id": "r", "content": self.h.read_evidence(0, 0)}]
        turns += [{"role": "tool", "tool_call_id": f"l{n}", "content": self.h.list_evidence(n)} for n in range(3)]
        parts = []
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "trace", side_effect=lambda event, **data: parts.append(data)
                              if event == "context_fitted" else None):
                fitted = self.h.fit_exchange(turns, lambda candidate: self.h.prompt_size(candidate, []) <= 760)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertEqual(parts[-1]["part"], "evidence only")
        self.assertTrue(all(m["content"].startswith("{") for m in fitted[1:]), [m["content"][:60] for m in fitted[1:]])

    def test_a_dropped_read_is_named_by_integers_only(self):
        calls = [{"id": f"r{n}", "type": "function", "function": {"name": "read_evidence", "arguments": arguments}}
                 for n, arguments in enumerate([json.dumps({"index": [0] * 300, "offset": 0}),
                                                json.dumps({"index": 1e15, "offset": True}),
                                                json.dumps({"index": 4, "offset": 7}), "[" * 20000, "[4, 7]"])]
        calls.append({"id": "l", "type": "function", "function": {"name": "list_evidence", "arguments": '{"offset": "1"}'}})
        calls.append({"id": "x", "type": "function", "function": {"name": "mystery", "arguments": "[" * 20000}})
        with self.nested_too_deep():
            note = self.h.dropped_note(calls, list(range(len(calls))))
        self.assertEqual(note, "7 calls in this turn were dropped for room; call them again separately; "
                               "read_evidence at index:offset ?:0, ?:?, 4:7, ?:?, ?:?; list_evidence at offset ?")

    def test_a_crowded_evidence_turn_shows_pages_before_notes(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(12)]
        self.enable_evidence()
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(12)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)} for n in range(12)]
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + 2200), patch.object(
                    self.h, "call_model", side_effect=AssertionError("unseen pages must not be folded")):
                messages, kept, summary = self.h.prepare_context(
                    "system", "task", "SUMMARY: " + "earlier pages were read. " * 60, turns, "", [], 2048, 100000)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        results = [m["content"] for m in messages[3:] if m["role"] == "tool"]
        self.assertTrue(results and all(r.startswith('{"index"') and json.loads(r)["content"] for r in results), results[:1])

    def cut_turn(self, reads, room, others=0, review=True, text=None, thought=None):
        """One turn of `reads` parallel page reads and `others` directory listings, beside the turn's
        own `text` and the `thought` of a think call if given, fitted to `room` request bytes, during
        a review or not: the messages sent and the context_fitted events."""
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(reads)]
        self.enable_evidence()
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(reads)]
        calls += [{"id": f"d{n}", "type": "function",
                   "function": {"name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}} for n in range(others)]
        results = [{"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)} for n in range(reads)]
        results += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 40} for n in range(others)]
        if thought is not None:
            calls.append({"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thought": thought})}})
            results.append({"role": "tool", "tool_call_id": "t", "content": "noted"})
        turns = [{"role": "assistant", "content": text, "tool_calls": calls}] + results
        parts = []
        token = self.h.EVIDENCE_PAGE.set((600, 512) if review else None)
        try:
            with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + room), patch.object(
                    self.h, "call_model", side_effect=AssertionError("unseen pages must not be folded")), patch.object(
                    self.h, "trace", side_effect=lambda event, **data: parts.append(data) if event == "context_fitted" else None):
                messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertLessEqual(self.h.prompt_size(messages, []), room)
        return messages, parts

    def shortened_notes(self, messages):
        """The pages of a fitted turn, and each "shortened" note with the position of its page."""
        pages = [json.loads(m["content"]) for m in messages[3:] if m["role"] == "tool" and m["content"].startswith("{")]
        return pages, [(n, page["shortened"]) for n, page in enumerate(pages) if "shortened" in page]

    def test_a_crowded_turn_cut_to_a_few_characters_a_page_names_its_pages(self):
        # Reads cut to one bound of a few characters a page and nothing dropped: without a note the
        # reviewer would send the same turn again. Four reads are the fewest the rule notes: the
        # reviewer's room holds three.
        for reads, room in ((12, 4400), (5, 1700), (4, 1400)):
            with self.subTest(reads=reads, room=room):
                messages, parts = self.cut_turn(reads, room)
                self.assertEqual(parts[-1]["part"], "results")
                self.assertEqual(len(messages[2]["tool_calls"]), reads)      # nothing dropped
                pages, notes = self.shortened_notes(messages)
                self.assertEqual(len(pages), reads)
                self.assertTrue(all(0 < len(page["content"]) < 100 for page in pages), [len(p["content"]) for p in pages])
                self.assertEqual([n for n, _ in notes], [0])                 # one note, on the first page
                named = re.fullmatch(rf"{reads} pages in this turn were shortened for room; read on from their next_offset "
                                     r"with fewer calls beside them; read_evidence at index:offset ([\d:, ]+)", notes[0][1])
                self.assertIsNotNone(named, notes[0][1])
                self.assertEqual(named.group(1).split(", "), [f"{page['index']}:{page['next_offset']}" for page in pages])
                self.assertTrue(all(page["next_offset"] == len(page["content"]) for page in pages))

    def test_a_turn_cut_without_crowding_its_evidence_calls_carries_no_shortened_note(self):
        # The reviewer's room holds three reads, so with three or fewer, or pages that still show
        # more than the extra calls cost, sending fewer calls would not read more: the scenario
        # matrix found that a note there only makes a reviewer slower. Directory listings beside the
        # reads are not evidence calls: at room 7800 the reads would be noted if they were counted.
        for reads, room, others, review in ((3, 1600, 1, True), (3, 1200, 0, True), (12, 8000, 0, True),
                                            (12, 7800, 2, True), (12, 4400, 0, False)):
            with self.subTest(reads=reads, room=room, others=others, review=review):
                messages, parts = self.cut_turn(reads, room, others, review)
                self.assertEqual(parts[-1]["part"], "results")
                pages, notes = self.shortened_notes(messages)
                self.assertEqual(len(pages), reads)
                self.assertTrue(all(page["next_offset"] == len(page["content"]) for page in pages))   # every page was cut
                self.assertEqual(notes, [])

    def test_a_last_resort_that_keeps_every_read_names_the_pages_it_shortened(self):
        # The results stage can step over the narrow band of bounds at which pages of a few
        # characters fit (there a page is shorter than the note that would replace it), and the
        # turn of notes alone may not fit either: then the last resort keeps every read at a few
        # characters a page. Emulate that: nothing fits until the last resort builds a turn.
        messages, _ = self.cut_turn(12, 4400)                                  # the pages, for the turn below
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(12)]
        turns = [{"role": "assistant", "content": None, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": self.h.read_evidence(n, 0)} for n in range(12)]
        limit, started, parts, real_note = self.h.prompt_size(messages[2:], []), [], [], self.h.dropped_note

        def dropped_note(*args):                       # called only as the last resort builds a turn
            started.append(True)
            return real_note(*args)
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "dropped_note", side_effect=dropped_note), patch.object(
                    self.h, "trace", side_effect=lambda event, **data: parts.append(data) if event == "context_fitted" else None):
                fitted = self.h.fit_exchange(turns, lambda candidate: bool(started) and self.h.prompt_size(candidate, []) <= limit)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertEqual(parts, [{"part": "evidence only", "kept": 12, "dropped": 0}])
        pages = [json.loads(m["content"]) for m in fitted[1:]]
        self.assertTrue(all(page["content"] and "dropped" not in page for page in pages))
        self.assertTrue(pages[0]["shortened"].startswith("12 pages in this turn were shortened for room"))
        self.assertTrue(pages[0]["shortened"].endswith(
            "read_evidence at index:offset " + ", ".join(f"{p['index']}:{p['next_offset']}" for p in pages)))
        self.assertEqual(sum("shortened" in page for page in pages), 1)

    def test_a_last_resort_that_drops_a_call_names_it_and_not_the_pages_it_shortened(self):
        # Six reads and a directory listing: the last resort keeps the reads, each cut short, and
        # drops the listing. Naming the dropped call already says to send fewer, so the pages it
        # shortened go unnamed, though it kept every evidence call. (Their names would fit here too,
        # and leave each page one character instead of 20.)
        messages, parts = self.cut_turn(6, 1950, others=1)
        self.assertEqual(parts[-1], {"part": "evidence only", "kept": 6, "dropped": 1})
        pages, notes = self.shortened_notes(messages)
        self.assertEqual([n for n, page in enumerate(pages) if "dropped" in page], [0])
        self.assertEqual(notes, [])
        self.assertEqual([(page["next_offset"], len(page["content"])) for page in pages], [(20, 20)] * 6)  # every page was cut

    def test_a_last_resort_traces_the_turns_words_only_where_it_cuts_its_text(self):
        # Three reads and six directory listings beside a think call with a long thought, in a room that
        # holds the reads alone: the last resort keeps them and drops the other calls, the think call
        # among them, as its event counts. Beside a short text it cuts no word it keeps, so no words event
        # follows; beside a long one it cuts the text to its start and end.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(3)]
        self.enable_evidence()
        calls = [{"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps(
            {"thought": "Read the next pages, then compare them with the task. " * 6})}}]
        calls += [{"id": f"r{n}", "type": "function", "function": {
            "name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(3)]
        calls += [{"id": f"d{n}", "type": "function", "function": {
            "name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}} for n in range(6)]
        for text, words in (("Reading on.", []), ((WORDS * 20)[:1000], [{"part": "words", "bound": 200}])):
            with self.subTest(text=len(text)):
                turns = [{"role": "assistant", "content": text, "tool_calls": calls},
                         {"role": "tool", "tool_call_id": "t", "content": "noted"}]
                turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": h.read_evidence(n, 0)} for n in range(3)]
                turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 333} for n in range(6)]
                parts = []
                token = h.EVIDENCE_PAGE.set((600, 512))
                try:
                    with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                        fitted = h.fit_exchange(turns, lambda turn: h.prompt_size(turn, []) <= 1900)
                finally:
                    h.EVIDENCE_PAGE.reset(token)
                self.assertEqual([c["id"] for c in fitted[0]["tool_calls"]], ["r0", "r1", "r2"])
                self.assertEqual(fitted[0]["content"], h.clip_bytes(text, 200))
                self.assertEqual(parts, [{"part": "evidence only", "kept": 3, "dropped": 7}] + words)

    def test_a_crowded_reviewer_that_reads_on_with_fewer_calls_finishes(self):
        # Sixteen long records read sixteen at a time are cut to a few characters a page, dropping
        # nothing. The turn says so, and a reviewer that then halves its reads finishes well within
        # its step limit; without the note it sends the same crowded turn until the limit.
        self.budget.observations = []
        for n in range(16):
            lines = [f"tests/test_{n}_{m}.py passed" for m in range(120)]
            if n == 15:
                lines[115] = "tests/test_15_115.py FAILED"
            self.budget.observations.append({"agent": "worker", "tool": "run_shell",
                                             "arguments": json.dumps({"command": f"pytest part {n}"}), "result": "\n".join(lines)})
        outcomes = {}
        for noted in (True, False):
            state = {"width": 16, "cursor": dict.fromkeys(range(16), 0), "seen": dict.fromkeys(range(16), ""),
                     "requests": 0, "notes": 0}

            def model(messages, tools, max_tokens=4096, extras=None, state=state):
                if messages[0]["content"].startswith("Summarise this agent transcript"):
                    return self.h.Reply("SUMMARY: the records are being read page by page.", [])
                state["requests"] += 1
                newest = max(i for i, m in enumerate(messages) if m["role"] != "tool")
                results = [m["content"] for m in messages[newest + 1:]]
                if any("shortened for room" in r or "dropped for room" in r or r.startswith(self.h.NO_ROOM) for r in results):
                    state["notes"] += 1
                    state["width"] = max(1, state["width"] // 2)
                for page in (json.loads(r) for r in results if r.startswith('{"index"')):
                    if page["offset"] == state["cursor"][page["index"]]:
                        state["seen"][page["index"]] += page["content"]
                        state["cursor"][page["index"]] = page["next_offset"]
                unread = [n for n in sorted(state["cursor"]) if state["cursor"][n] is not None]
                if not unread:
                    return self.h.Reply("FAIL" if "FAILED" in state["seen"][15] else "PASS", [])
                return self.h.Reply("", [{"id": f"read{state['requests']}-{n}", "name": "read_evidence",
                                          "arguments": json.dumps({"index": n, "offset": state["cursor"][n]})}
                                         for n in unread[:state["width"]]])
            with patch.object(self.h, "call_model", side_effect=model), patch.object(
                    self.h, "with_shortened", self.h.with_shortened if noted else lambda turn, *_: turn):
                verdict = self.h.review("T" * 1000, "A" * 600, "max")
            outcomes[noted] = (verdict.splitlines()[0], state["requests"], state["notes"])
        self.assertEqual(outcomes[True][0], "FAIL")
        self.assertLess(outcomes[True][1], 30, outcomes)
        self.assertGreater(outcomes[True][2], 0)
        self.assertTrue(outcomes[False][0].startswith("Stopped at the 40-step limit"), outcomes)

    def fitted_turn(self, calls, room, share=None, text=None):
        """One reviewer turn of the evidence `calls`, each a tool name and its arguments, beside the
        turn's own `text` if given, fitted to `room` request bytes during a review: the messages
        sent, the context_fitted events and the results as the calls returned them. The calls run
        outside a review, or, given a review's EVIDENCE_PAGE as `share`, as a turn of that many
        reads runs them there."""
        page, turn = self.h.EVIDENCE_PAGE.set(share), self.h.EVIDENCE_TURN.set((len(calls), 0, ()))
        try:
            results = [getattr(self.h, name)(**arguments) for name, arguments in calls]
        finally:
            self.h.EVIDENCE_TURN.reset(turn)
            self.h.EVIDENCE_PAGE.reset(page)
        turns = [{"role": "assistant", "content": text, "tool_calls": [
            {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
            for n, (name, arguments) in enumerate(calls)]}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": result} for n, result in enumerate(results)]
        parts = []
        token = self.h.EVIDENCE_PAGE.set(share or (600, 512))
        try:
            with patch.object(self.h, "CONTEXT_WINDOW", 4096 + 2048 + room), patch.object(
                    self.h, "call_model", side_effect=AssertionError("unseen pages must not be folded")), patch.object(
                    self.h, "trace", side_effect=lambda event, **data: parts.append(data) if event == "context_fitted" else None):
                messages, kept, summary = self.h.prepare_context("system", "task", "", turns, "", [], 2048, 100000)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertLessEqual(self.h.prompt_size(messages, []), room)
        return messages, parts, results

    def evidence_shown(self, turn):
        """What the evidence a turn's read pages show costs: the request bytes the turn takes beyond
        what it would with every page empty, the same bytes if the request kept non-ASCII text as
        UTF-8, and the characters the pages' text takes beyond that. A "shortened" note counts in
        none of them."""
        def sent(empty):
            messages = []
            for m in turn:
                if m["role"] == "tool" and m["content"].startswith('{"index"'):
                    page = {key: value for key, value in json.loads(m["content"]).items() if key != "shortened"}
                    m = dict(m, content=self.h.json_text(dict(page, content="") if empty else page))
                messages.append(m)
            return messages

        def utf8(messages):
            return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
        shown, empty = sent(False), sent(True)
        return (self.h.prompt_size(shown, []) - self.h.prompt_size(empty, []), utf8(shown) - utf8(empty),
                sum(len(a["content"]) - len(b["content"]) for a, b in zip(shown, empty) if a["role"] == "tool"))

    def extra_calls_cost(self, turn):
        """What the rule charges a crowded turn's calls beyond three: their calls and result envelopes
        (page_overhead), and for each the mean over the turn's results of what a result costs besides
        the evidence it shows (a page with no text or entries, or a whole note), measured as the
        request carries it, and two bytes for its quotes, which its envelope holds already. Fewer
        calls would free less: page_overhead counts a 64-character id and long arguments."""
        fields = 0
        for m in turn[1:]:
            page = json.loads(m["content"]) if m["content"].startswith("{") else None
            unseen = m["content"]                                             # the result but for its evidence
            if isinstance(page, dict) and ("content" in page or "items" in page):
                page = {key: value for key, value in page.items() if key != "shortened"}
                unseen = self.h.json_text(dict(page, content="") if "content" in page else dict(page, items=[]))
            fields += self.h.prompt_size([dict(m, content=unseen)], []) - self.h.prompt_size([dict(m, content="")], []) + 2
        calls = len(turn) - 1
        return self.h.page_overhead(calls) - self.h.page_overhead(3) + fields * (calls - 3) // calls

    def small_then_long_pages(self, small, long):
        """The pages of `small` small records and then `long` records whose results are 3000 plain
        characters, each read whole from offset 0."""
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}",
                                     "result": "wrote 2 characters"} for n in range(small)]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 3000}
                                     for n in range(long)]
        self.enable_evidence()
        return [self.h.read_evidence(n, 0) for n in range(small + long)]

    def turn_cut_to(self, pages, bound, calls=None):
        """A reviewer turn whose evidence `calls` (as fitted_turn takes them; by default, reads of the
        first records in order) returned `pages`, each cut to `bound` bytes as the results stage cuts
        them, and the same turn as with_shortened returns it during a review."""
        calls = calls or [("read_evidence", {"index": n, "offset": 0}) for n in range(len(pages))]
        turn = [{"role": "assistant", "content": None, "tool_calls": [
            {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
            for n, (name, arguments) in enumerate(calls)]}]
        turn += [{"role": "tool", "tool_call_id": f"c{n}", "content": self.h.shorten_result(page, name, bound)}
                 for n, (page, (name, _)) in enumerate(zip(pages, calls))]
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            return turn, self.h.with_shortened(turn, [(n + 1, page) for n, page in enumerate(pages)])
        finally:
            self.h.EVIDENCE_PAGE.reset(token)

    def test_a_crowded_turn_is_noted_only_while_its_pages_show_less_than_its_extra_calls_cost(self):
        # Fewer calls show more only when the evidence a crowded turn's pages show costs the request
        # less than its calls beyond three do, both counted in request bytes (extra_calls_cost:
        # calls, envelopes and each page's own fields). The request escapes an accented character
        # as six bytes, not its one character or two bytes of UTF-8: counted in characters, six
        # reads of non-ASCII records that already showed more than their extra calls cost got the
        # note, and an obedient reviewer slowed down.
        reads = [("read_evidence", {"index": n, "offset": 0}) for n in range(6)]
        with self.subTest("non-ASCII pages that show more than the extra calls cost, in fewer characters or UTF-8 bytes"):
            self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "é" * 600}
                                        for n in range(6)]
            self.enable_evidence()
            messages, parts, _ = self.fitted_turn(reads, 2850)
            shown, notes = self.shortened_notes(messages)
            self.assertEqual((parts[-1]["part"], len(shown)), ("results", 6))
            self.assertTrue(all(page["next_offset"] == len(page["content"]) for page in shown))   # every page was cut
            self.assertFalse(any(page["content"].isascii() for page in shown))       # and shows accented text
            self.assertEqual(notes, [])
            cost, utf8, characters = self.evidence_shown(messages[2:])
            threshold = self.extra_calls_cost(messages[2:])
            self.assertTrue(max(characters, utf8) < threshold <= cost, (characters, utf8, threshold, cost))
        for no_room in (0, 2):
            with self.subTest("pages that show one byte less than the extra calls cost, or as much", no_room=no_room):
                # No fitted turn carries the note this close to the threshold: one bound more shows
                # a byte more and drops the note, which costs more, so that turn fits first. So cut
                # the pages to one bound, as the results stage does, and ask with_shortened. Five
                # small records are shown whole, and the sixth, in plain text, shows at most a byte
                # more for each bound more. Two reads that found no room show nothing, and their
                # whole notes count as fields. The eight results' fields do not then divide evenly
                # by the calls: a mean rounded before it is charged would be a byte off.
                pages = self.small_then_long_pages(5, 1)
                pages += [f"{self.h.NO_ROOM} for evidence record {n} at offset 0; read it again with fewer calls beside it"
                          for n in range(6, 6 + no_room)]

                def shown_and_extra(bound, pages=pages):
                    turn = self.turn_cut_to(pages, bound)[0]
                    return self.evidence_shown(turn)[0], self.extra_calls_cost(turn)
                low, high = 0, max(len(page.encode("utf-8")) for page in pages)
                while high - low > 1:                 # the largest bound whose pages cost less than the calls
                    middle = (low + high) // 2
                    cost, threshold = shown_and_extra(middle)
                    low, high = (middle, high) if cost < threshold else (low, middle)
                under, noted = self.turn_cut_to(pages, low)   # a byte less than the calls cost: noted
                self.assertEqual([m["content"] == page for m, page in zip(under[1:], pages)],
                                 [True] * 5 + [False] + [True] * no_room)
                self.assertEqual(self.evidence_shown(under)[0], self.extra_calls_cost(under) - 1)
                self.assertEqual([n for n, m in enumerate(noted[1:]) if '"shortened"' in m["content"]], [5])
                over, noted = self.turn_cut_to(pages, high)   # one bound more: still cut, showing as much as the calls cost
                self.assertNotEqual(over[6]["content"], pages[5])
                self.assertEqual(self.evidence_shown(over)[0], self.extra_calls_cost(over))
                self.assertFalse(any('"shortened"' in m["content"] for m in noted[1:]), noted[6]["content"])

    def test_a_crowded_turn_carries_its_note_on_the_first_page_it_cut_not_on_a_page_shown_whole(self):
        # Five small records shown whole, then three long ones cut, in a turn of eight reads whose
        # pages show less than its calls beyond three cost: the note goes on the first long page,
        # not on the turn's first page, which lost nothing, nor on a later page cut.
        pages = self.small_then_long_pages(5, 3)
        bound = max(len(page.encode("utf-8")) for page in pages[:5])           # the small pages just whole
        turn, noted = self.turn_cut_to(pages, bound)
        self.assertEqual([m["content"] == page for m, page in zip(turn[1:], pages)], [True] * 5 + [False] * 3)
        self.assertLess(self.evidence_shown(turn)[0], self.extra_calls_cost(turn))   # so the turn is noted
        self.assertEqual([n for n, m in enumerate(noted[1:]) if "shortened" in json.loads(m["content"])], [5])

    def test_a_crowded_turn_names_each_cut_index_page_where_it_goes_on_and_not_a_page_shown_whole(self):
        # The note names a cut read by its index and the offset its page stopped at, and a cut
        # index page by the offset that lists the entries after those it shows. A small record
        # shown whole lost nothing to the cut, so it is not named.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(7)]
        self.budget.observations.append({"agent": "worker", "tool": "write_file", "arguments": json.dumps({"path": "a.txt"}),
                                         "result": "xx"})
        self.enable_evidence()
        calls = [("read_evidence", {"index": n, "offset": 0}) for n in range(7)]
        calls += [("list_evidence", {"offset": 0}), ("list_evidence", {"offset": 4}), ("read_evidence", {"index": 7, "offset": 0})]
        messages, parts, results = self.fitted_turn(calls, 4540)
        sent = [m["content"] for m in messages[3:]]
        self.assertEqual((parts[-1]["part"], len(sent)), ("results", 10))                # nothing dropped
        pages = [json.loads(text) for text in sent]
        notes = [(n, page.pop("shortened")) for n, page in enumerate(pages) if "shortened" in page]
        cut = [n for n, (page, result) in enumerate(zip(pages, results)) if self.h.json_text(page) != result]
        self.assertEqual(cut, list(range(9)))         # every read and index page, not the small record
        self.assertEqual(sent[9], results[9])
        reads = [f"{pages[n]['index']}:{pages[n]['next_offset']}" for n in cut if "content" in pages[n]]
        lists = [str(pages[n]["next_offset"]) for n in cut if "items" in pages[n]]
        self.assertEqual(notes, [(0, f"9 pages in this turn were shortened for room; read on from their next_offset with "
                                     f"fewer calls beside them; read_evidence at index:offset {', '.join(reads)}; "
                                     f"list_evidence at offset {', '.join(lists)}")])
        for page in (pages[n] for n in cut):          # each name goes on right after what its page shows
            if "items" in page:
                self.assertEqual(page["next_offset"], page["items"][-1]["index"] + 1)
                self.assertEqual(json.loads(self.h.list_evidence(page["next_offset"]))["items"][0]["index"], page["next_offset"])
            else:
                text = self.h.json_text(self.budget.observations[page["index"]])
                self.assertEqual(text[page["offset"]:page["next_offset"]], page["content"])
                self.assertTrue(text[page["next_offset"]:].startswith(
                    json.loads(self.h.read_evidence(page["index"], page["next_offset"]))["content"]))

    def test_a_crowded_turn_with_one_page_cut_names_it_alone_in_the_singular(self):
        # Eleven reads, each page as long as the turn's share of the room allows: nine finish their
        # records, one reads on in a long record and one in accented text. The share counts request
        # bytes and the cut the page's own bytes, of which the accented page has fewer: only the
        # long record's page is cut. The accented page stopped where its share did and says so in
        # its own next_offset, so the note does not name it.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(10)]
        self.budget.observations.append({"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": "notes.txt"}),
                                         "result": "é" * 600})
        self.enable_evidence()
        calls = [("read_evidence", {"index": 0, "offset": 0})]
        calls += [("read_evidence", {"index": n, "offset": len(self.h.json_text(self.budget.observations[n])) - 20})
                  for n in range(1, 10)]
        calls.append(("read_evidence", {"index": 10, "offset": 0}))
        messages, parts, results = self.fitted_turn(calls, 4850, share=(3000, 1000))
        sent = [m["content"] for m in messages[3:]]
        self.assertEqual((parts[-1]["part"], len(sent)), ("results", 11))                # nothing dropped
        self.assertEqual(sent[1:], results[1:])                                          # nor cut, but the first
        self.assertEqual([json.loads(result)["next_offset"] for result in results[1:-1]], [None] * 9)
        self.assertIsInstance(json.loads(results[-1])["next_offset"], int)              # the accented page goes on
        page = json.loads(sent[0])
        self.assertEqual(page.pop("shortened", None), "1 page in this turn was shortened for room; read on from its "
                         f"next_offset with fewer calls beside it; read_evidence at index:offset 0:{page['next_offset']}")
        self.assertLess(page["next_offset"], json.loads(results[0])["next_offset"])

    def test_a_crowded_turn_that_fits_without_the_note_is_not_cut_below_where_it_fits(self):
        # The note costs bytes, so a crowded turn can fit at a bound at which its pages show enough
        # to go without the note and not at the bounds just below, where they show less and carry
        # it. Here bound 317 fits exactly with no note, 299 to 316 carry the note and do not fit,
        # and 298 fits with it. A search that took every smaller bound to fit when one did ended at
        # 298: less evidence, and a note the rule does not give the turn that fits.
        messages, parts = self.cut_turn(12, 6704)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts[-1], {"part": "results", "bound": 317})
        self.assertEqual(notes, [])
        self.assertEqual(sum(len(page["content"]) for page in pages), 2482)
        originals = [self.h.read_evidence(n, 0) for n in range(12)]            # the pages cut_turn read

        def cut_to(bound):                                                      # the request's size, and the note
            plain, noted = self.turn_cut_to(originals, bound)
            return self.h.prompt_size(self.h.build_messages("system", "task", "", noted, ""), []), noted != plain
        self.assertEqual(cut_to(317), (6704, False))
        self.assertEqual({noted and size > 6704 for size, noted in map(cut_to, range(299, 317))}, {True})
        size, noted = cut_to(298)
        self.assertTrue(noted and size <= 6704, (size, noted))

    def test_a_crowded_turn_that_fits_a_character_a_page_is_not_cut_to_no_room_notes(self):
        # Without the note the turn fits up to bound 94. With it, it fits at bound 81, each of the
        # 12 pages showing one character and the note naming them; at 82 to 93 it does not. At 80
        # two pages have no room and ten show a character, which with the note does not fit; from
        # 79 down every read is a note saying it had no room, which fits again. A search that took
        # every smaller bound to fit when one did ended at 79: twelve no-room notes and no evidence.
        messages, parts = self.cut_turn(12, 3406)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts[-1], {"part": "results", "bound": 81})
        self.assertEqual([len(page["content"]) for page in pages], [1] * 12)
        self.assertEqual([n for n, _ in notes], [0])
        self.assertTrue(notes[0][1].startswith("12 pages in this turn were shortened for room"), notes)
        originals = [self.h.read_evidence(n, 0) for n in range(12)]            # the pages cut_turn read

        def cut_to(bound):                    # request sizes without and with the note, the note, no-room notes
            plain, noted = self.turn_cut_to(originals, bound)
            sizes = [self.h.prompt_size(self.h.build_messages("system", "task", "", turn, ""), []) for turn in (plain, noted)]
            return *sizes, noted != plain, sum(m["content"].startswith(self.h.NO_ROOM) for m in noted[1:])
        self.assertTrue(cut_to(94)[0] <= 3406 < cut_to(95)[0])
        self.assertEqual({noted and size > 3406 for _, size, noted, _ in map(cut_to, range(82, 95))}, {True})
        self.assertEqual(cut_to(80)[2:], (True, 2))
        self.assertGreater(cut_to(80)[1], 3406)
        self.assertEqual(cut_to(79)[1:], (3406, False, 12))
        _, parts = self.cut_turn(12, 3380)            # at 3380 neither fits, so the last resort takes over
        self.assertEqual(parts, [{"part": "evidence only", "kept": 11, "dropped": 1}])

    def test_a_crowded_turn_keeps_a_small_page_whole_where_cutting_it_would_add_it_to_the_note(self):
        # Two reads near the end of their records, with pages of 126 and 135 bytes, and four long
        # reads. At bound 135 both small pages are shown whole and the turn fits, its note naming
        # the four long pages. At 134 the second small page is cut too, and its name in the note
        # costs more than the bound saves, so the turn does not fit; from 133 down it fits again. A
        # search that took the bounds from 126 up to cut every page alike ended at 133.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "y" * (1500 + 7 * n)}
                                    for n in range(2)]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 3000}
                                     for n in range(4)]
        self.enable_evidence()
        texts = [self.h.json_text(row) for row in self.budget.observations]
        calls = [("read_evidence", {"index": n, "offset": len(texts[n]) - 40 - 9 * n}) for n in range(2)]
        calls += [("read_evidence", {"index": n, "offset": 0}) for n in range(2, 6)]
        messages, parts, results = self.fitted_turn(calls, 2236)
        sent = [m["content"] for m in messages[3:]]
        self.assertEqual(parts[-1], {"part": "results", "bound": 135})
        self.assertEqual([len(result.encode("utf-8")) for result in results[:2]], [126, 135])
        self.assertEqual(sent[:2], results[:2])                                  # the small pages, whole
        pages = [json.loads(text) for text in sent[2:]]
        self.assertEqual(pages[0].pop("shortened"), "4 pages in this turn were shortened for room; read on from their "
                         "next_offset with fewer calls beside them; read_evidence at index:offset "
                         + ", ".join(f"{page['index']}:{page['next_offset']}" for page in pages))

        def size(bound):                                                        # the request's size, noted
            turn = [messages[2]] + [dict(m, content=self.h.shorten_result(result, "read_evidence", bound))
                                    for m, result in zip(messages[3:], results)]
            token = self.h.EVIDENCE_PAGE.set((600, 512))
            try:
                noted = self.h.with_shortened(turn, [(n + 1, result) for n, result in enumerate(results)])
            finally:
                self.h.EVIDENCE_PAGE.reset(token)
            return self.h.prompt_size(self.h.build_messages("system", "task", "", noted, ""), [])
        self.assertEqual([size(bound) <= 2236 for bound in (136, 135, 134, 133)], [False, True, False, True])

    def test_a_crowded_turn_is_not_cut_below_a_bound_where_its_note_no_longer_applies(self):
        # Six records of 92 characters, read whole, and two of accented text. At bound 224 the six
        # small pages are whole and the turn carries the note, which does not fit. At 223 each small
        # page is cut by its last character: it shows a byte less, but its next_offset of null
        # becomes 91, two bytes less, so the calls beyond three are charged 8 bytes less while the
        # pages show 6 less. No note, and the turn fits, as at 222. From 221 to 213 the note applies
        # again and does not fit, and 212 fits with it. A search that took the note to apply at every
        # smaller bound once it did ended at 212: less evidence, and a note the rule does not give
        # the turn that fits.
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}", "result": "✓" * 18}
                                    for n in range(6)]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "é" * 2000}
                                     for n in range(2)]
        self.enable_evidence()
        messages, parts, results = self.fitted_turn([("read_evidence", {"index": n, "offset": 0}) for n in range(8)], 4102)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts[-1], {"part": "results", "bound": 223})
        self.assertEqual(notes, [])
        self.assertEqual([len(page["content"]) for page in pages], [91] * 6 + [99] * 2)

        def cut_to(bound):                                                      # the request's size, and the note
            plain, noted = self.turn_cut_to(results, bound)
            return self.h.prompt_size(self.h.build_messages("system", "task", "", noted, ""), []), noted != plain
        size, noted = cut_to(224)
        self.assertTrue(noted and size > 4102, (size, noted))
        self.assertEqual([cut_to(bound) for bound in (223, 222)], [(4084, False)] * 2)
        self.assertEqual({noted and size > 4102 for size, noted in map(cut_to, range(213, 222))}, {True})
        size, noted = cut_to(212)
        self.assertTrue(noted and size <= 4102, (size, noted))

    def test_a_crowded_turn_ends_where_its_note_no_longer_applies_below_many_bounds_that_carry_it(self):
        # Eleven records of 89 characters, read whole, and an index page that shows one entry at any
        # bound from 188 to 324. Without the note the turn fits up to 324, but from there down to 230
        # it carries the note and does not fit. At 229 each record's page is cut by its last
        # character, as above: no note, and the turn fits, as at 228. From 227 to 225 the note
        # applies again and does not fit, and 224 fits with it. A search that looked for a turn
        # without the note only just below 324, or not at all, ended at 224.
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}", "result": "\U0001f600" * 15}
                                    for n in range(11)]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": "src/module.py"}),
                                      "result": "ok"} for n in range(8)]
        self.enable_evidence()
        calls = [("read_evidence", {"index": n, "offset": 0}) for n in range(11)] + [("list_evidence", {"offset": 11})]
        messages, parts, results = self.fitted_turn(calls, 6700)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts[-1], {"part": "results", "bound": 229})
        self.assertEqual(notes, [])
        self.assertEqual([len(page["content"]) for page in pages[:11]] + [len(pages[11]["items"])], [88] * 11 + [1])

        def cut_to(bound):                                                      # the request's size, and the note
            plain, noted = self.turn_cut_to(results, bound, calls)
            return self.h.prompt_size(self.h.build_messages("system", "task", "", noted, ""), []), noted != plain
        size, noted = cut_to(325)
        self.assertTrue(size > 6700 and not noted, (size, noted))
        self.assertEqual({noted and size > 6700 for size, noted in map(cut_to, range(230, 325))}, {True})
        self.assertEqual([cut_to(bound) for bound in (229, 228)], [(6568, False)] * 2)
        self.assertEqual({noted and size > 6700 for size, noted in map(cut_to, range(225, 228))}, {True})
        size, noted = cut_to(224)
        self.assertTrue(noted and size <= 6700, (size, noted))

    def test_a_crowded_turn_that_fits_with_its_note_ends_where_it_fits_without_one(self):
        # Eight small records, shown whole, and an index page of entries with long arguments. At
        # bound 844 the index page shows a third entry, which costs more than the note does: the
        # turn does not fit there even without the note. At 843 it fits with it, so the search ends
        # where it would without the note, and the turn carries it.
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}", "result": "wrote 2 characters"}
                                    for n in range(8)]
        self.budget.observations += [{"agent": "worker", "tool": "run_shell", "arguments": json.dumps({"command": "x" * 200}),
                                      "result": "ok"} for n in range(20)]
        self.enable_evidence()
        calls = [("read_evidence", {"index": n, "offset": 0}) for n in range(8)] + [("list_evidence", {"offset": 8})]
        messages, parts, results = self.fitted_turn(calls, 4300)
        sent = [m["content"] for m in messages[3:]]
        self.assertEqual(parts[-1], {"part": "results", "bound": 843})
        self.assertEqual(sent[:8], results[:8])                                          # the small records, whole
        index = json.loads(sent[8])
        self.assertEqual(index.pop("shortened"), "1 page in this turn was shortened for room; read on from its next_offset "
                         "with fewer calls beside it; list_evidence at offset 10")
        self.assertEqual([item["index"] for item in index["items"]], [8, 9])

        def size(bound):                                                                 # without the note
            turn = self.turn_cut_to(results, bound, calls)[0]
            return self.h.prompt_size(self.h.build_messages("system", "task", "", turn, ""), [])
        self.assertTrue(size(843) < self.h.prompt_size(messages, []) <= 4300 < size(844), (size(843), size(844)))

    def test_a_crowded_turn_can_end_just_below_the_size_of_a_page_it_would_show_whole(self):
        # One small page of 188 bytes and eight long ones, in a turn whose pages show less than its
        # extra calls cost. At bound 188 the small page is whole and the note names the other eight.
        # At 187 the small page is cut too and the note names it, but every page shows less: that
        # turn is the first that fits, at the top of the bounds that cut all nine alike.
        self.small_then_long_pages(1, 8)
        messages, parts, results = self.fitted_turn([("read_evidence", {"index": n, "offset": 0}) for n in range(9)], 3850)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual((parts[-1], len(results[0].encode("utf-8"))), ({"part": "results", "bound": 187}, 188))
        self.assertTrue(notes[0][1].startswith("9 pages in this turn were shortened for room"), notes)

        def size(bound):                                                        # the request's size, noted
            return self.h.prompt_size(self.h.build_messages("system", "task", "", self.turn_cut_to(results, bound)[1], ""), [])
        self.assertTrue(size(187) <= 3850 < size(188), (size(187), size(188)))

    def test_a_crowded_turn_can_end_below_the_sizes_of_several_pages_it_would_show_whole(self):
        # Eight small records, whole in pages of 180 to 194 bytes, and four long reads. Without the
        # note the turn fits up to bound 203, where the eight are whole. With it, the turn does not
        # fit from there down to 177, and does at 176, where all twelve pages are cut. The eight are
        # cut one after another, so the bounds from 203 down to 176 lie in nine stretches that cut
        # every page alike: a search that gave up after eight ended on twelve no-room notes.
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}", "result": "w" * (10 + 2 * n)}
                                    for n in range(8)]
        self.budget.observations += [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                      "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(4)]
        self.enable_evidence()
        messages, parts, results = self.fitted_turn([("read_evidence", {"index": n, "offset": 0}) for n in range(12)], 4950)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts[-1], {"part": "results", "bound": 176})
        self.assertEqual([len(result.encode("utf-8")) for result in results[:8]], list(range(180, 195, 2)))
        self.assertTrue(notes[0][1].startswith("12 pages in this turn were shortened for room"), notes)

        def cut_to(bound):                    # request sizes without and with the note, the note, pages shown whole
            plain, noted = self.turn_cut_to(results, bound)
            sizes = [self.h.prompt_size(self.h.build_messages("system", "task", "", turn, ""), []) for turn in (plain, noted)]
            return *sizes, noted != plain, sum(m["content"] == result for m, result in zip(plain[1:], results))
        self.assertTrue(cut_to(203)[0] <= 4950 < cut_to(204)[0])
        self.assertEqual({noted and size > 4950 for _, size, noted, _ in map(cut_to, range(177, 204))}, {True})
        self.assertEqual([cut_to(bound)[3] for bound in range(203, 176, -1)],
                         [8] * 10 + [whole for whole in range(7, 0, -1) for _ in range(2)] + [0] * 3)
        self.assertTrue(cut_to(176)[2] and cut_to(176)[1] <= 4950, cut_to(176))

    def largest_noted_bound(self, cut, originals, high, fits, crowded=False):
        """The bound a crowded turn should end on: the largest at which it fits once with_shortened
        has noted it, at or below the bound at which it fits without the note, bisected as the search
        did before the note (without it the turn grows with the bound, and the note only adds
        bytes); None if there is none. cut(bound) cuts the turn without the note, and `originals` and
        `crowded` are what with_shortened takes."""
        low, top = 0, high
        while top - low > 1:
            middle = (low + top) // 2
            low, top = (middle, top) if fits(cut(middle)) else (low, middle)
        return next((bound for bound in range(low, -1, -1)
                     if fits(self.h.with_shortened(cut(bound), originals, crowded))), None)

    def test_crowded_turns_end_on_the_largest_bound_at_which_they_fit_with_their_note(self):
        # Random crowded reviewer turns of reads (some of small records of at most 100 characters,
        # or near their record's end), index pages and directory listings, each fitted to a room
        # near the bound below which its pages show less than its calls beyond three cost. The
        # results stage, and a last resort that keeps every read, end on the bound
        # largest_noted_bound gives, and nothing else.
        h, rnd = self.h, random.Random(22)
        texts = [lambda n: f"wrote {n * 7} characters", lambda n: "é" * rnd.randrange(60, 900),
                 lambda n: "".join(f"record {n} line {m}\n" for m in range(rnd.randrange(8, 90))),
                 lambda n: "".join(f'"key {m}": "a\\\\b {n}"\n' for m in range(rnd.randrange(8, 70)))]
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "result": texts[n % 4](n),
                                     "arguments": json.dumps({"path": f"f{n}.txt"}) if n % 4 else "{}"} for n in range(32)]
        self.enable_evidence()
        records = [h.json_text(row) for row in self.budget.observations]
        self.assertTrue(all(len(text) <= 100 for text in records[::4]), [len(text) for text in records[::4]])
        cases, fewer = Counter(), 0
        for case in range(48):
            last_resort = case % 2 == 1
            calls = [("read_evidence", {"index": (index := rnd.randrange(32)),
                                        "offset": rnd.choice([0, 0, rnd.randrange(len(records[index])),
                                                              max(0, len(records[index]) - rnd.randrange(1, 200))])})
                     for _ in range(rnd.randrange(4, 13))]
            calls += [("list_evidence", {"offset": rnd.randrange(32)}) for _ in range(rnd.choice([0, 0, 1, 2]))]
            calls += [] if last_resort else [("list_dir", {"path": f"d{n}"}) for n in range(rnd.choice([0, 0, 1, 2]))]
            results = [getattr(h, name)(**arguments) if name in h.EVIDENCE_TOOLS else "entry\n" * rnd.randrange(1, 120)
                       for name, arguments in calls]
            turns = [{"role": "assistant", "content": None, "tool_calls": [
                {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
                for n, (name, arguments) in enumerate(calls)]}]
            turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": result} for n, result in enumerate(results)]

            cuts = {}

            def cut(bound, turns=turns, calls=calls, cuts=cuts):   # the turn as fit_exchange cuts it
                if bound not in cuts:
                    cuts[bound] = [turns[0]] + [dict(m, content=h.shorten_result(
                        m["content"], name, bound if name in h.EVIDENCE_TOOLS else max(bound, 200)))
                        for m, (name, _) in zip(turns[1:], calls)]
                return cuts[bound]
            originals = [(n + 1, result) for n, ((name, _), result) in enumerate(zip(calls, results)) if name in h.EVIDENCE_TOOLS]
            high = max(len(result.encode("utf-8")) for result in results) + last_resort
            token = h.EVIDENCE_PAGE.set((600, 512))
            try:
                low, top = 0, high                                    # about the bound from which no note applies
                while top - low > 1:
                    middle = (low + top) // 2
                    cost = sum(h.evidence_cost(cut(middle)[at]["content"]) for at, _ in originals)
                    low, top = (low, middle) if cost >= self.extra_calls_cost(
                        [cut(middle)[0]] + [cut(middle)[at] for at, _ in originals]) else (middle, top)
                bound = min(max(top + rnd.randrange(-30, 30), 1), high - 1)
                room = h.prompt_size(cut(bound), []) + rnd.randrange(3 * len(calls))
                if not last_resort:                                       # a last resort fits no turn before it starts
                    room = min(room, h.prompt_size(turns, []) - 1)        # too small for the turn uncut
                started, parts, real_note = [], [], h.dropped_note

                def dropped_note(*args):                               # called once the last resort builds a turn
                    started.append(True)
                    return real_note(*args)

                def fits(candidate, room=room):
                    return h.prompt_size(candidate, []) <= room
                with patch.object(h, "dropped_note", side_effect=dropped_note), patch.object(
                        h, "trace", side_effect=lambda event, **data: parts.append(data) if event == "context_fitted" else None):
                    fitted = h.fit_exchange(turns, (lambda c: bool(started) and fits(c)) if last_resort else fits)
                best = self.largest_noted_bound(cut, originals, high, fits)
                expected = None if best is None else h.with_shortened(cut(best), originals)
            finally:
                h.EVIDENCE_PAGE.reset(token)
            with self.subTest(case=case, last_resort=last_resort, room=room, best=best):
                if last_resort and expected is not None and not any(m["content"].startswith(h.NO_ROOM) for m in expected[1:]):
                    self.assertEqual(parts, [{"part": "evidence only", "kept": len(calls), "dropped": 0}])
                    self.assertEqual(fitted, expected)
                elif last_resort:                                         # with pages, the last resort keeps fewer calls
                    self.assertNotEqual(parts[-1:], [{"part": "evidence only", "kept": len(calls), "dropped": 0}])
                    fewer += 1
                elif best is not None:
                    self.assertEqual(parts[-1], {"part": "results", "bound": best})
                    self.assertEqual(fitted, expected)
                else:
                    self.assertNotIn("results", [part["part"] for part in parts])
                cases[last_resort, expected is not None and expected != cut(best)] += 1
        self.assertTrue(len(cases) == 4 and min(cases.values()) >= 4, cases)    # each stage ends noted, and not
        self.assertGreater(fewer, 0)                                            # and a last resort keeps fewer calls

    def own_words(self, head):
        """The text and the think thoughts an assistant turn carries."""
        return [head["content"] or ""] + [json.loads(c["function"]["arguments"])["thought"]
                                          for c in head["tool_calls"] if c["function"]["name"] == "think"]

    def words_kept_whole(self):
        """Fit turns as if their own words could not be cut."""
        return patch.object(self.h, "quieter", side_effect=lambda head, limit=200, as_written=True: head)

    def test_a_crowded_turns_own_words_give_way_before_its_pages_are_cut_to_a_few_characters(self):
        # Twelve reads beside 4000 characters of the reviewer's own text. Beside the whole text the
        # turn fits at two or three characters a page, with a note asking for fewer calls. Beside
        # the text's start and end the same room holds 226 characters of each page and the note.
        text = (WORDS * 60)[:4000]
        with self.words_kept_whole():
            messages, _ = self.cut_turn(12, 7444, text=text)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(([len(page["content"]) for page in pages][:10], len(notes)), ([3] * 10, 1))
        messages, parts = self.cut_turn(12, 7444, text=text)
        pages, notes = self.shortened_notes(messages)
        self.assertEqual(parts, [{"part": "results", "bound": 338},            # only the turn sent is traced
                                 {"part": "words", "bound": len(messages[2]["content"])}])
        self.assertEqual([len(page["content"]) for page in pages], [226] * 12)
        self.assertEqual([n for n, _ in notes], [0])
        self.assertLess(len(messages[2]["content"]), 250)
        self.assertTrue(text.startswith(messages[2]["content"][:80]) and text.endswith(messages[2]["content"][-80:]))

    def test_words_that_give_way_keep_their_start_and_end_where_no_byte_more_fits(self):
        # The twelve reads above in a byte less room: the pages that fit beside the words' start
        # and end leave them no byte more, and the request still fits (cut_turn checks it).
        text = (WORDS * 60)[:4000]
        messages, parts = self.cut_turn(12, 7443, text=text)
        self.assertEqual(parts, [{"part": "results", "bound": 338}, {"part": "words", "bound": 200}])
        self.assertEqual(messages[2]["content"], self.h.clip_bytes(text, 200))

    def test_a_turn_whose_words_give_way_is_noted_where_it_is_beside_its_whole_words(self):
        # Shorter words make room for a crowded turn's pages, but fewer calls would make room for
        # the words as well, so it keeps the note even where its pages then show more than its
        # extra calls cost. A turn that carries no note beside its whole words gets none.
        text = (WORDS * 60)[:4000]
        for reads, room, noted in ((12, 7444, True), (12, 10600, True), (5, 6000, True), (5, 6200, False), (3, 6000, False)):
            with self.subTest(reads=reads, room=room):
                with self.words_kept_whole():
                    messages, _ = self.cut_turn(reads, room, text=text)
                before = self.evidence_shown(messages[2:])[0]
                self.assertEqual(bool(self.shortened_notes(messages)[1]), noted)
                messages, _ = self.cut_turn(reads, room, text=text)
                self.assertLess(len(messages[2]["content"]), 4000)              # the words gave way
                self.assertGreater(self.evidence_shown(messages[2:])[0], 2 * before)
                self.assertEqual(bool(self.shortened_notes(messages)[1]), noted)
                if room == 10600:
                    self.assertGreater(self.evidence_shown(messages[2:])[0], self.extra_calls_cost(messages[2:]))

    def test_a_few_reads_beside_long_words_are_shown_whole_and_the_words_cut_no_further_than_they_need(self):
        # A turn of up to three reads never carries a note, and long words took its room too: one
        # read showed 16 characters of its page beside 4000 characters of text. The pages are shown
        # whole instead, and the words keep all the room they leave.
        words = (WORDS * 60)[:4000]
        for reads, room, kind, few in ((1, 4420, "text", 16), (1, 4580, "thought", 24), (2, 4700, "text", 34),
                                       (2, 4840, "thought", 30), (3, 7000, "text", 1659)):
            with self.subTest(reads=reads, kind=kind):
                with self.words_kept_whole():
                    messages, _ = self.cut_turn(reads, room, **{kind: words})
                self.assertEqual(sum(len(page["content"]) for page in self.shortened_notes(messages)[0]), few)
                messages, parts = self.cut_turn(reads, room, **{kind: words})
                sent = [m["content"] for m in messages[3:] if m["content"] != "noted"]
                self.assertEqual(sent, [self.h.read_evidence(n, 0) for n in range(reads)])
                kept = max(map(len, self.own_words(messages[2])))
                self.assertTrue(1000 < kept < 4000, kept)
                self.assertEqual(parts, [{"part": "words", "bound": kept}])   # no result was cut, only the words
                head = dict(messages[2], content=words) if kind == "text" else dict(messages[2], tool_calls=[
                    c if c["id"] != "t" else dict(c, function={"name": "think", "arguments": json.dumps({"thought": words})})
                    for c in messages[2]["tool_calls"]])
                self.assertEqual(messages[2], self.h.quieter(head, kept))
                longer = messages[:2] + [self.h.quieter(head, kept + 1)] + messages[3:]
                self.assertGreater(self.h.prompt_size(longer, []), room)

    def test_a_turns_own_words_stay_whole_where_its_pages_show_as_much_as_cutting_them_would_free(self):
        # Three reads beside 2650 characters of text: the pages show exactly what cutting the text
        # would free, and it stays whole. Beside a character more of it they show less, and it
        # gives way until the pages are whole.
        for length, less in ((2650, 0), (2651, 1)):
            with self.subTest(length=length):
                text = (WORDS * 60)[:length]
                with self.words_kept_whole():
                    loud, _ = self.cut_turn(3, 6000, text=text)
                freed = self.h.prompt_size([loud[2]], []) - self.h.prompt_size([self.h.quieter(loud[2])], [])
                self.assertEqual((loud[2]["content"], self.evidence_shown(loud[2:])[0]), (text, freed - less))
                messages, _ = self.cut_turn(3, 6000, text=text)
                if less:
                    self.assertEqual([m["content"] for m in messages[3:]], [self.h.read_evidence(n, 0) for n in range(3)])
                    self.assertLess(len(messages[2]["content"]), 1000)
                else:
                    self.assertEqual(messages, loud)

    def test_only_a_reviewers_reads_have_its_own_words_give_way_to_their_pages(self):
        # Another agent's results are still cut before its words, and so are a reviewer's results
        # that are not evidence. Where no cut of the results fits, the words still give way, and
        # the results are shown whole beside them, the words keeping the room the results leave.
        text = (WORDS * 60)[:4000]
        messages, parts = self.cut_turn(12, 7444, review=False, text=text)
        self.assertEqual(([part["part"] for part in parts], messages[2]["content"]), (["results"], text))
        messages, parts = self.cut_turn(0, 8700, others=12, text=text)
        self.assertEqual(([part["part"] for part in parts], messages[2]["content"]), (["results"], text))
        self.assertEqual([len(m["content"]) for m in messages[3:]], [204] * 12)
        for review in (False, True):
            messages, parts = self.cut_turn(0, 8600, others=12, review=review, text=text)
            self.assertEqual([m["content"] for m in messages[3:]], ["entry\n" * 40] * 12)
            head, kept = dict(messages[2], content=text), len(messages[2]["content"])
            self.assertTrue(200 < kept < 4000, kept)
            self.assertEqual(messages[2], self.h.quieter(head, kept, as_written=False))
            longer = messages[:2] + [self.h.quieter(head, kept + 1, as_written=False)] + messages[3:]
            self.assertGreater(self.h.prompt_size(longer, []), 8600)
            self.assertEqual(parts, [{"part": "words", "bound": kept}])

    def test_a_turns_own_words_give_way_only_where_that_shows_more_of_its_pages(self):
        # A page that is whole beside a directory listing cut short has nothing to gain.
        text = (WORDS * 60)[:4000]
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": "{}", "result": "wrote 2 characters"}]
        self.enable_evidence()
        page = self.h.read_evidence(0, 0)
        calls = [{"id": "r", "type": "function", "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}},
                 {"id": "d", "type": "function", "function": {"name": "list_dir", "arguments": '{"path": "."}'}}]
        turns = [{"role": "assistant", "content": text, "tool_calls": calls},
                 {"role": "tool", "tool_call_id": "r", "content": page},
                 {"role": "tool", "tool_call_id": "d", "content": "entry\n" * 400}]
        room = self.h.prompt_size(turns, []) - 1500
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            fitted = self.h.fit_exchange(turns, lambda turn: self.h.prompt_size(turn, []) <= room)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertEqual(fitted[:2], turns[:2])                   # the text and the page, whole
        self.assertIn("[context clipped]", fitted[2]["content"])

    def test_a_turns_own_words_give_way_to_its_pages_and_not_to_a_file_read_beside_them(self):
        # One read beside a 6000-byte read_file result and 4000 characters of text. Beside the whole
        # text the page shows all but a byte of its evidence, and the file result is cut alike. The
        # words give way for that byte, and the file result keeps what it had: refitting beside the
        # text's start and end let it grow as well, to 5070 bytes, and cut the text to 200 characters.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": "f.txt"}),
                                     "result": "".join(f"record 0 line {m}\n" for m in range(60))}]
        self.enable_evidence()
        page = h.read_evidence(0, 0)
        text = ("The reviewer explains what it checks next. " * 100)[:4000]
        listing = "".join(f"src/module_{n:04d}.py: def handler_{n}(request): return respond(request)\n" for n in range(100))[:6000]
        turns = [{"role": "assistant", "content": text, "tool_calls": [
            {"id": "r", "type": "function", "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}},
            {"id": "f", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "big.txt"}'}}]},
                 {"role": "tool", "tool_call_id": "r", "content": page}, {"role": "tool", "tool_call_id": "f", "content": listing}]
        fits = lambda turn: h.prompt_size(turn, []) <= 7233                                   # noqa: E731
        parts = []
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with self.words_kept_whole():
                loud = h.fit_exchange(turns, fits)
            with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertEqual((loud[0]["content"], h.evidence_cost(page) - h.evidence_cost(loud[1]["content"])), (text, 1))
        self.assertEqual(len(loud[2]["content"].encode("utf-8")), 1327)
        self.assertEqual(fitted[1:], [turns[1], loud[2]])                 # the page whole, the file result as it was
        self.assertEqual(fitted[0]["content"], h.clip_bytes(text, 3997))
        self.assertTrue(fits(fitted))
        self.assertEqual(parts, [{"part": "results", "bound": len(page.encode("utf-8"))},    # the bound the page was cut to
                                 {"part": "words", "bound": 3997}])

    def words_beside_a_file_read(self, size, *calls):
        """A reviewer turn: 4000 characters of text beside a read, a `size`-byte read_file result and any
        `calls`, each answered "noted". Returns the turn and the page the read shows."""
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": "f.txt"}),
                                     "result": "".join(f"record 0 line {m}\n" for m in range(60))}]
        self.enable_evidence()
        page = h.read_evidence(0, 0)
        text = ("The reviewer explains what it checks next. " * 100)[:4000]
        listing = "".join(f"src/module_{n:04d}.py: def handler_{n}(request): return respond(request)\n" for n in range(100))[:size]
        turns = [{"role": "assistant", "content": text, "tool_calls": [
            {"id": "r", "type": "function", "function": {"name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}},
            {"id": "f", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "big.txt"}'}}, *calls]},
                 {"role": "tool", "tool_call_id": "r", "content": page}, {"role": "tool", "tool_call_id": "f", "content": listing}]
        return turns + [{"role": "tool", "tool_call_id": c["id"], "content": "noted"} for c in calls], page

    def test_a_turns_own_words_give_way_to_its_pages_and_not_to_a_file_read_that_fits_whole_beside_them(self):
        # The same turn with a 2000-byte read_file result, in a room where the page and the file result
        # both fit whole beside the text's start and end. The file result still keeps what it had beside
        # the whole text, and the words the rest: sent whole, it took 682 characters of the text.
        h = self.h
        turns, page = self.words_beside_a_file_read(2000)
        text = turns[0]["content"]
        fits = lambda turn: h.prompt_size(turn, []) <= 7228                                   # noqa: E731
        self.assertTrue(fits([h.quieter(turns[0])] + turns[1:]))         # whole results fit beside shorter words
        parts = []
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with self.words_kept_whole():
                loud = h.fit_exchange(turns, fits)
            with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertEqual(len(loud[2]["content"].encode("utf-8")), 1326)
        self.assertEqual(fitted[1:], [turns[1], loud[2]])                 # the page whole, the file result as it was
        self.assertEqual(fitted[0]["content"], h.clip_bytes(text, 3993))
        self.assertTrue(fits(fitted))
        self.assertEqual(parts, [{"part": "results", "bound": len(page.encode("utf-8"))}, {"part": "words", "bound": 3993}])

    def test_words_that_give_way_are_sent_only_where_they_fit(self):
        # with_words() reads the think calls again, deeper in the stack, where on Python 3.11 a call
        # nested near the recursion limit can parse otherwise than it did. Whatever turn it gives, the
        # turn sent fits: here it gives the words whole, which do not, and the turn measured beside
        # the words' start and end is sent instead, its results traced once.
        h = self.h
        turns, page = self.words_beside_a_file_read(2000)
        fits = lambda turn: h.prompt_size(turn, []) <= 7228                                   # noqa: E731
        parts = []
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(h, "with_words", side_effect=lambda head, results, fits: (10 ** 9, [head] + results)) as words:
                with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                    fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertEqual(words.call_count, 1)
        self.assertFalse(fits([turns[0]] + fitted[1:]))
        self.assertEqual(fitted[0], h.quieter(turns[0]))
        self.assertTrue(fits(fitted))
        self.assertEqual(parts, [{"part": "results", "bound": len(page.encode("utf-8"))}, {"part": "words", "bound": 200}])

    def test_words_that_give_way_are_measured_beside_a_think_call_as_the_model_wrote_it(self):
        # The same turn with a short thought the model sent as \u escapes, which take more room in the
        # request than the thought written again. The words keep nearly all of their characters,
        # measured beside the call as written: measured beside it written again, they would not fit as
        # sent, and only their start and end would.
        h = self.h
        arguments = json.dumps({"thought": "正在检查这一页的测试结果。" * 4})          # json.dumps writes \u escapes
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": arguments}}
        turns, _ = self.words_beside_a_file_read(2000, think)
        fits = lambda turn: h.prompt_size(turn, []) <= 7700                                   # noqa: E731
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertTrue(fits(fitted))
        self.assertEqual(fitted[0]["tool_calls"][2], think)
        self.assertGreater(len(fitted[0]["content"]), 3900)

    def test_a_thought_as_long_as_the_limit_is_left_as_the_model_wrote_it(self):
        # quieter() cuts a thought longer than its limit. One of just the limit needs no cut, so its
        # call stays as the model wrote it, accents and all as \u escapes, which writing the call again
        # would spell out; one byte less and the thought is cut.
        h = self.h
        thought = "Vérifier la page suivante, puis la précédente. " * 6
        call = {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thought": thought})}}
        head = {"role": "assistant", "content": None, "tool_calls": [call]}
        limit = len(thought.encode("utf-8"))
        self.assertEqual(h.quieter(head, limit), head)
        self.assertEqual(h.quieter(head, limit - 1)["tool_calls"][0]["function"]["arguments"],
                         h.json_text({"thought": h.clip_bytes(thought, limit - 1)}))

    def test_a_turn_with_no_room_beside_its_whole_words_is_noted_only_by_what_its_pages_show(self):
        # Five reads beside 8000 characters of text: beside the whole text no cut of the pages fits,
        # so the words go to their start and end, as before, and the pages fit beside them showing
        # more than the calls beyond three cost. That turn carries no note.
        text = (WORDS * 120)[:8000]
        messages, parts = self.cut_turn(5, 6000, text=text)
        self.assertEqual([part["part"] for part in parts], ["results", "words"])
        self.assertEqual(parts[-1], {"part": "words", "bound": 200})
        self.assertEqual(messages[2]["content"], self.h.clip_bytes(text, 200))
        pages, notes = self.shortened_notes(messages)
        self.assertTrue(all(page["next_offset"] is not None for page in pages))         # every page was cut
        self.assertGreater(self.evidence_shown(messages[2:])[0], self.extra_calls_cost(messages[2:]))
        self.assertEqual(notes, [])

    def test_a_noted_turn_with_a_page_with_no_room_beside_its_whole_words_is_noted_by_what_its_pages_show(self):
        # Five reads and an index page beside 4000 characters of text: beside the whole text the reads
        # show a few characters each, noted, and the index page has no room, so the words go to their
        # start and end, as before. Beside them the pages show more than the calls beyond three cost,
        # and the turn carries no note: only a turn whose words gave way to the rule keeps it.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(6)]
        self.enable_evidence()
        text = (WORDS * 60)[:4000]
        calls = [("read_evidence", {"index": n, "offset": 0}) for n in range(5)] + [("list_evidence", {"offset": 0})]
        results = [getattr(h, name)(**arguments) for name, arguments in calls]
        turns = [{"role": "assistant", "content": text, "tool_calls": [
            {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
            for n, (name, arguments) in enumerate(calls)]}]
        turns += [{"role": "tool", "tool_call_id": f"c{n}", "content": result} for n, result in enumerate(results)]
        cut = [turns[0]] + [dict(m, content=h.shorten_result(m["content"], name, 100)) for m, (name, _) in zip(turns[1:], calls)]
        room = h.prompt_size(cut, []) + 200
        fits = lambda turn: h.prompt_size(turn, []) <= room                                   # noqa: E731
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with self.words_kept_whole():
                loud = h.fit_exchange(turns, fits)
            fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        self.assertTrue(loud[-1]["content"].startswith(h.NO_ROOM), loud[-1]["content"][:80])
        self.assertIn('"shortened"', loud[1]["content"])
        self.assertEqual(fitted[0]["content"], h.clip_bytes(text, 200))
        self.assertTrue(fits(fitted))
        self.assertGreater(self.evidence_shown(fitted)[0], self.extra_calls_cost(fitted))
        self.assertFalse(any('"shortened"' in m["content"] for m in fitted[1:]), [m["content"][:60] for m in fitted[1:]])

    def test_a_noted_turn_whose_pages_are_whole_beside_shorter_words_names_none(self):
        # Four reads of small records and two long listings beside 4000 characters of text: beside the
        # whole text the pages are cut to a few characters and noted. Beside shorter words every page
        # is whole, the listings stay cut as they were, and there is no page to name.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "write_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"line {m}\n" for m in range(30))} for n in range(4)]
        self.enable_evidence()
        text = (WORDS * 60)[:4000]
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(4)]
        calls += [{"id": f"d{n}", "type": "function", "function": {"name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}}
                  for n in range(2)]
        pages = [h.read_evidence(n, 0) for n in range(4)]
        turns = [{"role": "assistant", "content": text, "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": page} for n, page in enumerate(pages)]
        turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 600} for n in range(2)]
        names = ["read_evidence"] * 4 + ["list_dir"] * 2
        cut = [turns[0]] + [dict(m, content=h.shorten_result(m["content"], name, 95 if name != "list_dir" else 200))
                            for m, name in zip(turns[1:], names)]
        room = h.prompt_size(cut, []) + 200                                                   # a few characters a page, and a note
        fits = lambda turn: h.prompt_size(turn, []) <= room                                   # noqa: E731
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with self.words_kept_whole():
                loud = h.fit_exchange(turns, fits)
            fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        loud_pages = [json.loads(m["content"]) for m in loud[1:5]]
        self.assertTrue(all(p["next_offset"] is not None for p in loud_pages) and "shortened" in loud_pages[0], loud_pages[0])
        self.assertEqual([m["content"] for m in fitted[1:5]], pages)
        self.assertEqual(fitted[5:], loud[5:])
        self.assertTrue(fits(fitted))

    def test_a_noted_turn_whose_pages_are_whole_beside_shorter_words_and_a_long_evidence_error_names_none(self):
        # Four reads of small records and a fifth evidence call answered by a long error, beside 1500
        # characters of text: beside the whole text the pages are cut to a few characters and noted.
        # Beside shorter words every page is whole, but the error, the largest evidence result, is still
        # cut, so the turn does not take the shortcut for whole pages and reaches with_shortened() with
        # no page to name. It is sent as it is; noting it raised IndexError.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(6))} for n in range(4)]
        self.enable_evidence()
        pages = [h.read_evidence(n, 0) for n in range(4)]
        error = ("ERROR: " + "the evidence record could not be read. " * 40)[:1500]
        calls = [{"id": f"r{n}", "type": "function",
                  "function": {"name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(5)]
        turns = [{"role": "assistant", "content": (WORDS * 60)[:1500], "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": page} for n, page in enumerate(pages)]
        turns.append({"role": "tool", "tool_call_id": "r4", "content": error})
        fits = lambda turn: h.prompt_size(turn, []) <= 3400                                   # noqa: E731
        token = h.EVIDENCE_PAGE.set((600, 512))
        try:
            with self.words_kept_whole():
                loud = h.fit_exchange(turns, fits)
            fitted = h.fit_exchange(turns, fits)
        finally:
            h.EVIDENCE_PAGE.reset(token)
        loud_pages = [json.loads(m["content"]) for m in loud[1:5]]
        self.assertTrue(all(p["next_offset"] is not None for p in loud_pages) and "shortened" in loud_pages[0], loud_pages[0])
        self.assertEqual([m["content"] for m in fitted[1:5]], pages)                         # every page whole, none named
        self.assertTrue(fitted[5]["content"].startswith("ERROR: ") and "[context clipped]" in fitted[5]["content"])
        self.assertTrue(fits(fitted))

    def test_words_that_give_way_beside_a_lone_surrogate_cut_only_the_word_clip_bytes_can_cut(self):
        # Three reads beside two words, one holding a lone surrogate, which clip_bytes cannot cut: a text
        # beside a long thought, and a thought beside a long text. The words give way to the pages as in
        # any turn: the word with the surrogate stays as it is, the other is cut no further than it takes,
        # and the pages are shown whole. Measuring the surrogate's word for the lengths at which a word is
        # whole raised UnicodeEncodeError out of fit_exchange.
        h = self.h
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m}\n" for m in range(60))} for n in range(3)]
        self.enable_evidence()
        pages = [h.read_evidence(n, 0) for n in range(3)]
        odd, long = "\ud83d" + (WORDS * 10)[:400], (WORDS * 60)[:4000]
        fits = lambda turn: h.prompt_size(turn, []) <= 7000                                   # noqa: E731
        for case, text, thought in (("text", odd, long), ("thought", long, odd)):
            with self.subTest(case=case):
                think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thought": thought})}}
                calls = [think] + [{"id": f"r{n}", "type": "function", "function": {
                    "name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}} for n in range(3)]
                turns = [{"role": "assistant", "content": text, "tool_calls": calls},
                         {"role": "tool", "tool_call_id": "t", "content": "noted"}]
                turns += [{"role": "tool", "tool_call_id": f"r{n}", "content": page} for n, page in enumerate(pages)]
                token = h.EVIDENCE_PAGE.set((600, 512))
                try:
                    fitted = h.fit_exchange(turns, fits)
                finally:
                    h.EVIDENCE_PAGE.reset(token)
                self.assertTrue(fits(fitted))
                self.assertEqual([m["content"] for m in fitted[2:]], pages)                  # every page whole
                if case == "text":
                    self.assertEqual(fitted[0]["content"], odd)
                    kept = len(json.loads(fitted[0]["tool_calls"][0]["function"]["arguments"])["thought"])
                else:
                    self.assertEqual(fitted[0]["tool_calls"][0], think)
                    kept = len(fitted[0]["content"])
                self.assertTrue(200 < kept < 4000, kept)
                self.assertEqual(fitted[0], h.quieter(turns[0], kept))
                self.assertFalse(fits([h.quieter(turns[0], kept + 1)] + fitted[1:]))

    def test_words_cut_to_fit_keep_a_thought_whole_where_it_fits_only_whole(self):
        # Kept whole, a thought sheds clip_bytes' marker, so a turn can fit with it whole though not
        # with it a byte shorter: 8000 characters of text and a thought of 2890 fit 6000 bytes with
        # the thought whole and the text cut alike, and not with both cut at 2889. Beside a thought
        # of 2893, 6007 bytes hold a byte more of the text than of the thought. Where the think call
        # is sent as its thought alone (not as_written), so is it tried at the thought's own length:
        # as written, its other arguments would take the room the whole thought fits in.
        h = self.h
        for length, room, limit, as_written in ((2890, 6000, 2890, True), (2893, 6007, 2894, True), (2890, 6000, 2890, False)):
            arguments = {"thought": ("Checking the page. " * 400)[:length]}
            if not as_written:
                arguments["plan"] = "read the next page"
            head = {"role": "assistant", "content": ("The reviewer explains its plan. " * 400)[:8000], "tool_calls": [
                {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps(arguments)}}]}
            results = [{"role": "tool", "tool_call_id": "t", "content": "noted"}]
            fits = lambda turn, room=room: h.prompt_size(turn, []) <= room                    # noqa: E731
            with self.subTest(length=length, as_written=as_written):
                self.assertFalse(fits([h.quieter(head, length - 1, as_written)] + results))
                self.assertEqual(h.with_words(head, results, fits, as_written),
                                 (limit, [h.quieter(head, limit, as_written)] + results))
                self.assertFalse(fits([h.quieter(head, limit + 1, as_written)] + results))
                self.assertEqual(fits([h.quieter(head, limit)] + results), as_written)

    def test_words_cut_to_fit_keep_the_longest_word_whole_that_fits(self):
        # 8000 characters of text and thoughts of n + 2 and n fit with the text cut to n + 2 and both
        # thoughts whole, and with the text and the longer thought cut to n, but at neither limit
        # between, where the longer thought cut costs more than whole. with_words tries the words'
        # own lengths from the longest down and keeps the first that fits: the longer thought whole.
        h = self.h
        for n in range(1000, 1012):
            head = {"role": "assistant", "content": ("The reviewer explains its plan. " * 400)[:8000], "tool_calls": [
                {"id": f"t{k}", "type": "function", "function": {"name": "think", "arguments": json.dumps(
                    {"thought": ("Checking the page. " * 100)[:length]})}} for k, length in ((1, n + 2), (2, n))]}
            results = [{"role": "tool", "tool_call_id": f"t{k}", "content": "noted"} for k in (1, 2)]
            room = h.prompt_size([h.quieter(head, n + 2)] + results, [])
            fits = lambda turn, room=room: h.prompt_size(turn, []) <= room                    # noqa: E731
            with self.subTest(n=n):
                self.assertEqual([fits([h.quieter(head, limit)] + results) for limit in range(n - 1, n + 4)],
                                 [False, True, False, True, False])
                self.assertEqual(h.with_words(head, results, fits), (n + 2, [h.quieter(head, n + 2)] + results))

    def test_words_cut_to_fit_keep_a_text_whole_where_it_fits_only_whole(self):
        # Cut a byte short, a text costs a byte more than whole, as clip_bytes' marker takes more than
        # the byte it saves: a turn that fits with its text whole does not with the text a byte
        # shorter. Beside a directory listing whose path makes with_words' bisection try just that
        # limit first, the turn is still sent whole: the text's own length is among those it tries.
        h = self.h
        text = (WORDS * 10)[:600]
        for pad in range(3000):
            head = {"role": "assistant", "content": text, "tool_calls": [
                {"id": "d", "type": "function", "function": {"name": "list_dir", "arguments": json.dumps({"path": "p" * pad})}}]}
            if (200 + h.prompt_size([head], [])) // 2 == len(text) - 1:              # the bisection's first limit
                break
        else:
            self.fail("no path makes the bisection try the limit a byte below the text's length first")
        results = [{"role": "tool", "tool_call_id": "d", "content": "entry"}]
        room = h.prompt_size([head] + results, [])
        fits = lambda turn: h.prompt_size(turn, []) <= room                                   # noqa: E731
        self.assertEqual([fits([h.quieter(head, limit)] + results) for limit in (len(text) - 2, len(text) - 1)], [True, False])
        self.assertEqual(h.with_words(head, results, fits)[1], [head] + results)

    def test_a_fit_that_cuts_the_turns_own_words_traces_the_limit_it_cut_them_to(self):
        # However the words give way, to the pages or, where no cut of the results fits beside them
        # whole, to what the results leave, the trace says so after the results' bound, if any: the
        # turn sent holds them as quieter() cuts them to that limit. These turns have no think call,
        # so where the text is kept whole the words are not traced. With every word whole, the words
        # are traced only where a think call the turn keeps is sent otherwise than the model wrote
        # it, as when the call is written again as its thought alone.
        text = (WORDS * 60)[:4000]
        for reads, room, others, review, cut in ((3, 7000, 0, True, False), (12, 7444, 0, True, True), (0, 8600, 12, True, False),
                                                (0, 8600, 12, False, False), (12, 7444, 0, False, True)):
            with self.subTest(reads=reads, room=room, others=others, review=review):
                messages, parts = self.cut_turn(reads, room, others, review, text=text)
                if messages[2]["content"] == text:
                    self.assertEqual([part["part"] for part in parts], ["results"])
                else:
                    self.assertEqual([part["part"] for part in parts], ["results"] * cut + ["words"])
                    self.assertEqual(messages[2], self.h.quieter(dict(messages[2], content=text), parts[-1]["bound"]))

    def test_words_that_give_way_where_the_results_find_no_room_keep_what_the_whole_results_leave(self):
        # Twelve directory listings beside 4000 characters of text and a think call with a misnamed
        # key: no cut of the listings fits beside the whole words, as each keeps 200 bytes, and beside
        # the words' start and end every listing is whole. The words take back the room the listings
        # leave, the think call still its thought alone; they kept 200 bytes, and 5000 went unused.
        # A turn the words do not fit is not sent: with_words() is checked as on the rule's turn.
        h = self.h
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thoughts": (WORDS * 60)[:3000]})}}
        calls = [think] + [{"id": f"d{n}", "type": "function", "function": {"name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}}
                           for n in range(12)]
        turns = [{"role": "assistant", "content": (WORDS * 60)[:4000], "tool_calls": calls},
                 {"role": "tool", "tool_call_id": "t", "content": "noted"}]
        turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 40} for n in range(12)]
        room = h.prompt_size(turns, []) - 5000
        fits = lambda turn: h.prompt_size(turn, []) <= room                                   # noqa: E731
        parts = []
        with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
            fitted = h.fit_exchange(turns, fits)
        self.assertEqual(fitted[1:], turns[1:])                                             # every result whole
        self.assertEqual(fitted[0]["tool_calls"][0]["function"]["arguments"], '{"thought": ""}')
        kept = len(fitted[0]["content"])
        self.assertTrue(200 < kept < 4000, kept)
        self.assertEqual(fitted[0], h.quieter(turns[0], kept, as_written=False))
        self.assertFalse(fits([h.quieter(turns[0], kept + 1, as_written=False)] + fitted[1:]))
        self.assertEqual(parts, [{"part": "words", "bound": kept}])
        parts.clear()
        with patch.object(h, "with_words", side_effect=lambda head, results, fits, as_written=True: (10 ** 9, [head] + results)) as words:
            with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
                fitted = h.fit_exchange(turns, fits)
        self.assertEqual(words.call_count, 1)
        self.assertEqual(fitted, [h.quieter(turns[0], as_written=False)] + turns[1:])
        self.assertEqual(parts, [{"part": "words", "bound": 200}])

    def test_a_think_call_written_as_its_thought_alone_beside_words_kept_whole_traces_the_longest_word(self):
        # The turn above in a room 2900 bytes short of it: beside the whole listings, the text fits whole
        # once the think call is its thought alone. The turn sent says other words than the model wrote,
        # so the fit is traced, but no word was cut: the bound is the text's length, not the limit
        # with_words() ends at, which is above every word.
        h = self.h
        text = (WORDS * 60)[:4000]
        think = {"id": "t", "type": "function", "function": {"name": "think", "arguments": json.dumps({"thoughts": (WORDS * 60)[:3000]})}}
        calls = [think] + [{"id": f"d{n}", "type": "function", "function": {"name": "list_dir", "arguments": json.dumps({"path": f"d{n}"})}}
                           for n in range(12)]
        turns = [{"role": "assistant", "content": text, "tool_calls": calls}, {"role": "tool", "tool_call_id": "t", "content": "noted"}]
        turns += [{"role": "tool", "tool_call_id": f"d{n}", "content": "entry\n" * 40} for n in range(12)]
        room = h.prompt_size(turns, []) - 2900
        fits = lambda turn: h.prompt_size(turn, []) <= room                                   # noqa: E731
        parts = []
        with patch.object(h, "trace", side_effect=lambda event, **data: parts.append(data)):
            fitted = h.fit_exchange(turns, fits)
        self.assertEqual(fitted[1:], turns[1:])                                             # every result whole
        self.assertEqual(fitted[0]["content"], text)                                        # and the text
        self.assertEqual(fitted[0]["tool_calls"][0]["function"]["arguments"], '{"thought": ""}')
        self.assertGreater(h.with_words(turns[0], turns[1:], fits, as_written=False)[0], len(text))
        self.assertEqual(parts, [{"part": "words", "bound": len(text)}])

    def test_a_reviewer_turn_without_evidence_is_fitted_as_another_agents_turn(self):
        # Twelve file reads beside 4000 characters of text show the reviewer no evidence: its words
        # have no page to give way to, and the turn is cut as outside a review, in as many tries.
        h = self.h
        calls = [{"id": f"f{n}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"b{n}.txt"})}}
                 for n in range(12)]
        turns = [{"role": "assistant", "content": (WORDS * 60)[:4000], "tool_calls": calls}]
        turns += [{"role": "tool", "tool_call_id": f"f{n}", "content": "".join(f"file {n} line {m}: some content here\n" for m in range(40))}
                  for n in range(12)]
        for room in (6000, 9000, 12000):
            outcome = {}
            for review in (None, (600, 512)):
                tries = []

                def fits(turn, room=room, tries=tries):
                    tries.append(1)
                    return h.prompt_size(turn, []) <= room
                token = h.EVIDENCE_PAGE.set(review)
                try:
                    outcome[review] = h.fit_exchange(turns, fits), len(tries)
                finally:
                    h.EVIDENCE_PAGE.reset(token)
            with self.subTest(room=room):
                self.assertEqual(outcome[(600, 512)], outcome[None])

    def test_reviewer_turns_keep_their_own_words_whole_unless_they_outweigh_the_evidence_beside_them(self):
        # Random reviewer turns of reads, index pages and directory listings beside text and think
        # thoughts, each fitted to a room where its pages show about what cutting its words would
        # free. The words stay whole while the pages show at least that much, or would show no more
        # beside shorter ones. Elsewhere the results are those that fit beside the words' start and
        # end, noted if they were beside the whole words, and the words are cut no further than it
        # takes to fit beside them. Where a page had no room beside the whole words, they are cut to
        # their start and end, as before.
        h, rnd = self.h, random.Random(21)
        texts = [lambda n: f"wrote {n * 7} characters", lambda n: "é" * rnd.randrange(60, 900),
                 lambda n: "".join(f"record {n} line {m}\n" for m in range(rnd.randrange(8, 90))),
                 lambda n: "".join(f'"key {m}": "a\\\\b {n}"\n' for m in range(rnd.randrange(8, 70)))]
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": texts[n % 4](n)} for n in range(32)]
        self.enable_evidence()
        records = [h.json_text(row) for row in self.budget.observations]

        def said():                                                # some of a reviewer's own words
            size = rnd.choice([120, 700, 2500, 5000])
            return rnd.choice([(WORDS * 70)[:size], ("正在检查这一页的测试结果。\n" * 400)[:size // 3]])
        cases = Counter()
        for case in range(400):                                    # 64 turns, and more until each kind of fit has 3
            if case >= 64 and len(cases) == 7 and min(cases.values()) >= 3:
                break
            whole_pages = case % 4 == 0                            # small pages, shown whole beside long listings
            calls = [("read_evidence", {"index": (index := rnd.randrange(8) * 4 if whole_pages else rnd.randrange(32)),
                                        "offset": 0 if whole_pages else rnd.choice([0, 0, rnd.randrange(len(records[index]))])})
                     for _ in range(rnd.choice([1, 2] if whole_pages else [1, 1, 2, 3, 4, 6, 9, 12]))]
            calls += [("list_evidence", {"offset": rnd.randrange(32)}) for _ in range(0 if whole_pages else rnd.choice([0, 0, 1]))]
            calls += [("list_dir", {"path": f"d{n}"}) for n in range(rnd.choice([1, 2] if whole_pages else [0, 0, 1, 2]))]
            calls += [("think", {"thought": said()}) for _ in range(rnd.choice([1, 1, 2] if whole_pages else [0, 1, 1, 2]))]
            rnd.shuffle(calls)
            results = [getattr(h, name)(**arguments) if name in h.EVIDENCE_TOOLS else "noted" if name == "think"
                       else "entry\n" * (rnd.randrange(150, 400) if whole_pages else rnd.randrange(1, 120)) for name, arguments in calls]
            text = said() if rnd.random() < 0.5 or "think" not in dict(calls) else None
            head = {"role": "assistant", "content": text, "tool_calls": [
                {"id": f"c{n}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
                for n, (name, arguments) in enumerate(calls)]}
            rest = [{"role": "tool", "tool_call_id": f"c{n}", "content": result} for n, result in enumerate(results)]
            originals = [(n + 1, result) for n, ((name, _), result) in enumerate(zip(calls, results)) if name in h.EVIDENCE_TOOLS]
            high = max(len(result.encode("utf-8")) for result in results)

            def cut(bound, head=head, others=None, rest=rest, calls=calls):     # the turn as fit_exchange cuts it
                return [head] + [dict(m, content=h.shorten_result(m["content"], name, bound if name in h.EVIDENCE_TOOLS
                                                                  else max(bound if others is None else min(bound, others), 200)))
                                 for m, (name, _) in zip(rest, calls)]

            def shown(turn, originals=originals):
                return sum(h.evidence_cost(turn[at]["content"]) for at, _ in originals)
            freed = h.prompt_size([head], []) - h.prompt_size([h.quieter(head)], [])
            low, top = 0, high                                     # about the bound at which the pages show as much
            while top - low > 1:
                middle = (low + top) // 2
                low, top = (low, middle) if shown(cut(middle)) >= freed else (middle, top)
            bound = rnd.randrange(250, high) if whole_pages else min(max(top + rnd.randrange(-60, 60), 1), high - 1)
            room = h.prompt_size(cut(bound), []) + rnd.randrange(3 * len(calls))

            def fits(candidate, room=room):
                return h.prompt_size(candidate, []) <= room

            def passed(head, crowded=False, others=None, cut=cut, originals=originals, high=high, fits=fits):   # beside these words
                if fits(turn := cut(high, head, others)):          # the bound, and the turn
                    return high, turn
                best = self.largest_noted_bound(lambda bound: cut(bound, head, others), originals, high, fits, crowded)
                return None if best is None else (best, h.with_shortened(cut(best, head, others), originals, crowded))
            token = h.EVIDENCE_PAGE.set((600, 512))
            try:
                loud, fitted = passed(head), h.fit_exchange([head] + rest, fits)
                paged = loud is not None and not any(m["content"].startswith(h.NO_ROOM) for m in loud[1][1:])
                noted = paged and any(m["content"].startswith("{") and "shortened" in json.loads(m["content"]) for m in loud[1][1:])
                # Beside shorter words the results that are not evidence keep what they had beside the whole words.
                quiet = passed(h.quieter(head), noted, loud[0] if paged else None)
            finally:
                h.EVIDENCE_PAGE.reset(token)
            with self.subTest(case=case, room=room, freed=freed):
                if paged and (shown(loud[1]) >= freed or quiet is None or shown(quiet[1]) <= shown(loud[1])):
                    self.assertEqual(fitted, loud[1])
                    cases["whole, outweighed" if shown(loud[1]) >= freed else "whole, no page would show more"] += 1
                elif paged:
                    self.assertEqual(fitted[1:], quiet[1][1:])
                    kept = max(len(words.encode("utf-8")) for words in self.own_words(fitted[0]))
                    limits = [limit for limit in range(200, kept + 6) if h.quieter(head, limit) == fitted[0]]
                    self.assertTrue(limits and fits(fitted), (kept, limits))
                    longer = [limits[-1] + 1] + [len(words.encode("utf-8")) for words in self.own_words(head)]
                    self.assertFalse(any(fits([h.quieter(head, limit)] + quiet[1][1:]) for limit in longer if limit > limits[-1]),
                                     (kept, limits))                # no longer words fit, not even a word kept whole
                    cases["cut, some kept" if limits[-1] > 250 else "cut to their start and end"] += 1
                    cases["cut, noted" if noted else "cut, not noted"] += 1
                elif quiet is not None:                            # a page with no room beside the whole words
                    self.assertEqual(fitted, quiet[1])
                    cases["cut for a page with no room"] += 1
        self.assertTrue(len(cases) == 7 and min(cases.values()) >= 3, cases)

    def test_a_noted_turns_first_three_reads_show_more_beside_the_same_long_words(self):
        # The note asks a crowded turn for fewer calls because three show more. Twelve reads beside
        # 5000 characters of text, which a page with no room cuts to its start and end, show 2566
        # bytes of evidence and the note. The first three in the same room show 4362, the text cut
        # no further than they need (on #21 they showed 297, beside the whole text).
        h, text, pages = self.h, (WORDS * 70)[:5000], 4650
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": json.dumps({"path": f"f{n}.txt"}),
                                     "result": "".join(f"record {n} line {m} check passed\n" for m in range(400))[:6000]}
                                    for n in range(12)]
        self.enable_evidence()
        room = self.request_size([]) + pages + h.TURN_WORDS + h.page_overhead(3)      # a review's, with no summary
        shown = {}
        for reads in (12, 3):
            messages, _, _ = self.fitted_turn([("read_evidence", {"index": n, "offset": 0}) for n in range(reads)],
                                              room, share=(pages, pages // 3), text=text)
            shown[reads] = (self.evidence_shown(messages[2:])[0], len(self.shortened_notes(messages)[1]),
                            messages[2]["content"] == h.clip_bytes(text, 200))
        self.assertEqual(shown[12], (2566, 1, True))
        self.assertEqual(shown[3], (4362, 0, False))

    def scripted_review(self, records, lines, width, kind, length, task, answer, effort, file=0):
        """A review of `records` records of `lines` test lines, the last failing near its end, by a
        reviewer that reads `width` of them a turn from each one's next_offset, beside `length`
        characters of its own "text" or "thought" (`kind`) in every turn, and beside a read of a
        `file`-byte workspace file if given: the verdict's first line and the requests it made."""
        self.budget.observations = []
        for n in range(records):
            body = [f"tests/test_{n}_{m}.py passed" for m in range(lines)]
            if n == records - 1:
                body[lines - 5] = f"tests/test_{n}_{lines - 5}.py FAILED"
            self.budget.observations.append({"agent": "worker", "tool": "run_shell",
                                             "arguments": json.dumps({"command": f"pytest part {n}"}), "result": "\n".join(body)})
        if file:
            (Path(self.h.WORKSPACE) / "files").mkdir(parents=True, exist_ok=True)
            for n in range(50):                                        # a call repeated more than twice is refused
                (Path(self.h.WORKSPACE) / "files" / f"f{n}.txt").write_text(("line of a workspace file\n" * 200)[:file],
                                                                             encoding="utf-8")
        state = {"cursor": dict.fromkeys(range(records), 0), "seen": dict.fromkeys(range(records), ""), "requests": 0}

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: the records are being read page by page.", [])
            state["requests"] += 1
            newest = max(i for i, m in enumerate(messages) if m["role"] != "tool")
            for page in (json.loads(m["content"]) for m in messages[newest + 1:] if m["content"].startswith('{"index"')):
                if page["offset"] == state["cursor"][page["index"]]:
                    state["seen"][page["index"]] += page["content"]
                    state["cursor"][page["index"]] = page["next_offset"]
            unread = [n for n in sorted(state["cursor"]) if state["cursor"][n] is not None]
            if not unread:
                return self.h.Reply("FAIL" if "FAILED" in state["seen"][records - 1] else "PASS", [])
            calls = [{"id": f"read{state['requests']}-{n}", "name": "read_evidence",
                      "arguments": json.dumps({"index": n, "offset": state["cursor"][n]})} for n in unread[:width]]
            words = (f"Turn {state['requests']}. " + WORDS * 70)[:length]
            if kind == "thought":
                calls.append({"id": f"t{state['requests']}", "name": "think", "arguments": json.dumps({"thought": words})})
            if file:
                calls.append({"id": f"f{state['requests']}", "name": "read_file",
                              "arguments": json.dumps({"path": f"files/f{state['requests'] % 50}.txt"})})
            return self.h.Reply("" if kind == "thought" else words, calls)
        with patch.object(self.h, "call_model", side_effect=model):
            verdict = self.h.review("T" * task, "A" * answer, effort)
        return verdict.splitlines()[0], state["requests"]

    def test_reviewers_with_long_words_beside_every_turn_finish(self):
        # Three reads a turn beside thoughts of 3400 characters stopped at the step limit, and beside
        # shorter or longer thoughts took up to 30 requests: the thoughts left the pages a few
        # characters, which no note said. Twelve reads beside 5000 characters of text took 19.
        for length in (3200, 3400, 3600):
            for kind in ("text", "thought"):
                with self.subTest(reads=3, length=length, kind=kind):
                    verdict, requests = self.scripted_review(3, 120, 3, kind, length, 1500, 1500, "max")
                    self.assertEqual(verdict, "FAIL")
                    self.assertLessEqual(requests, 9)                          # as beside no words at all
        with self.subTest(reads=12):
            verdict, requests = self.scripted_review(12, 60, 12, "text", 5000, 1000, 600, "xhigh")
            self.assertEqual(verdict, "FAIL")
            self.assertLessEqual(requests, 5)

    def test_one_or_two_reads_beside_long_words_read_as_fast_as_beside_none(self):
        # One read a turn beside 2000 or 4000 characters of thought took 25 requests at max where it
        # takes 7 beside none, and two reads 17 where they take 8; at xhigh, beside 4000 or 5000
        # characters, they took 7 and 5 where both take 4. Each read was sized when it ran to fit
        # beside the whole words, so the turn fitted and fit_exchange's rule never ran; where that left
        # a read only its third, the rule could show no more than the third.
        for effort, lengths, fewest in (("max", (2000, 4000), (7, 8)), ("xhigh", (4000, 5000), (4, 4))):
            for width in (1, 2):
                bare = self.scripted_review(3, 120, width, "text", 0, 1500, 1500, effort)
                self.assertEqual(bare, ("FAIL", fewest[width - 1]))
                for kind in ("text", "thought"):
                    for length in lengths:
                        with self.subTest(effort=effort, reads=width, kind=kind, length=length):
                            verdict, requests = self.scripted_review(3, 120, width, kind, length, 1500, 1500, effort)
                            self.assertEqual(verdict, "FAIL")
                            self.assertLessEqual(requests, bare[1])

    def test_a_read_beside_a_file_read_and_long_words_is_sized_beside_their_start_and_end(self):
        # One read a turn beside a 3000-byte file read and 2000 characters of text or thought. The
        # read is charged the words' start and end, and the file at the bound both share, so where the
        # words give way the page is shown whole beside them and the file keeps what it had beside the
        # whole words: the records read as fast as beside no words. Charged the whole words, a read
        # held its third, and the review took 25 requests where it takes 13.
        real, fitted = self.h.fit_exchange, []

        def fit(turns, fits):
            sent = real(turns, fits)
            if sent is not None and sent[0] != turns[0]:                        # the words gave way
                with self.words_kept_whole():
                    fitted.append((list(turns), real(turns, fits), list(sent)))    # the agent loop appends to sent
            return sent
        with patch.object(self.h, "fit_exchange", side_effect=fit):
            bare = self.scripted_review(3, 120, 1, "text", 0, 1500, 1500, "max", file=3000)
            self.assertEqual((bare, fitted), (("FAIL", 13), []))
            for kind in ("text", "thought"):
                with self.subTest(kind=kind):
                    fitted.clear()
                    verdict, requests = self.scripted_review(3, 120, 1, kind, 2000, 1500, 1500, "max", file=3000)
                    self.assertEqual(verdict, "FAIL")
                    self.assertLessEqual(requests, bare[1])
                    self.assertTrue(fitted)
                    for turns, loud, sent in fitted:                            # by call: r the read, f the file
                        read, beside, shown = ({m["tool_call_id"][0]: m["content"] for m in turn[1:]} for turn in (turns, loud, sent))
                        self.assertEqual(shown["r"], read["r"])                 # the page whole
                        self.assertEqual(shown["f"], beside["f"])               # the file as beside the whole words

    def test_a_read_charged_the_start_and_end_of_long_words_fits_whole_wherever_they_give_way(self):
        # One read a turn beside 1000 characters of text and two thoughts as long, whose starts and
        # ends take more than TURN_WORDS, with the summary of earlier pages at its floor. Each read is
        # charged them, so wherever the words give way the page is shown whole beside them, and it holds
        # more than a third. Charged none of the words, the pages were cut there; charged all of them,
        # each held its third.
        self.budget.observations = [{"agent": "worker", "tool": "run_shell", "arguments": "{}",
                                     "result": "\n".join(f"tests/test_{n}.py passed" for n in range(400))}]
        cuts, pages, said, thirds = self.result_cuts(), [], [], set()

        def model(messages, tools, max_tokens=4096, extras=None):
            if messages[0]["content"].startswith("Summarise this agent transcript"):
                return self.h.Reply("SUMMARY: " + "the record is being read page by page. " * 80, [])
            thirds.add(self.h.EVIDENCE_PAGE.get()[1])
            offset = 0
            if messages[-1]["role"] == "tool":
                said.append(next(m for m in reversed(messages) if m["role"] == "assistant")["content"])
                pages.append(messages[-1]["content"])
                offset = json.loads(pages[-1])["next_offset"]
                if offset is None:
                    return self.h.Reply("PASS", [])
            words = [(f"Turn {len(pages)}, part {k}. " + WORDS * 20)[:1000] for k in range(3)]
            return self.h.Reply(words[0], [{"id": f"t{len(pages)}-{k}", "name": "think", "arguments": json.dumps({"thought": words[k]})}
                                           for k in (1, 2)] + [{"id": f"r{len(pages)}", "name": "read_evidence",
                                                               "arguments": json.dumps({"index": 0, "offset": offset})}])
        with patch.object(self.h, "call_model", side_effect=model):
            self.assertEqual(self.h.review("T" * 1500, "A" * 1500, "max"), "PASS")
        (third,) = thirds
        self.assertTrue(len(pages) > 3 and min(map(len, said)) < 1000, (len(pages), list(map(len, said))))   # the words gave way
        self.assertEqual(cuts, [])                                                  # every page as it was read
        self.assertTrue(all(len(json.dumps(page)) > third for page in pages[:-1]), [len(json.dumps(p)) for p in pages])

    def test_a_lone_index_entry_too_large_is_listed_narrower(self):
        self.budget.observations = [{"agent": "worker", "tool": "write_file",
                                     "arguments": json.dumps({"path": "a.txt", "content": "\U0001f600" * 300}, ensure_ascii=False),
                                     "result": "written"}]
        self.enable_evidence()
        token = self.h.EVIDENCE_PAGE.set((300, 300))
        try:
            with patch.object(self.h, "MAX_TOOL_CHARS", 900):
                page = self.h.list_evidence(0)
        finally:
            self.h.EVIDENCE_PAGE.reset(token)
        self.assertTrue(page.startswith("{"), page[:120])
        self.assertEqual(json.loads(page)["items"][0]["index"], 0)

    def test_a_lone_read_that_cannot_fit_is_not_told_to_drop_other_calls(self):
        self.enable_evidence()
        token = self.h.EVIDENCE_PAGE.set((600, 512))
        try:
            with patch.object(self.h, "MAX_TOOL_CHARS", 40):
                self.assertFalse(self.h.read_evidence(0, 0).startswith(self.h.NO_ROOM))
                self.assertFalse(self.h.list_evidence(0).startswith(self.h.NO_ROOM))
                self.assertIn("read_evidence(0, 0)", self.h.list_evidence(0))
        finally:
            self.h.EVIDENCE_PAGE.reset(token)

    @staticmethod
    def read_call(ident, index):
        return {"id": ident, "name": "read_evidence", "arguments": json.dumps({"index": index, "offset": 0})}

    @staticmethod
    def dir_call(ident):
        return {"id": ident, "name": "list_dir", "arguments": json.dumps({"path": ident})}

    def stopped_turn(self, calls, stops, tools=None, label="reviewer"):
        """One turn of `calls`, with the run stopped by the calls whose ids are in `stops`: the ids
        of the calls run, in order, and the tool events traced, in call order."""
        self.enable_evidence()
        ran, events = [], []

        def execute(call, allowed, seen):
            ran.append(call["id"])
            if call["id"] in stops:
                raise self.h.BudgetExceeded("time budget")
            return f"ran {call['id']}"
        with patch.object(self.h, "execute", side_effect=execute), patch.object(
                self.h, "call_model", return_value=self.h.Reply("", calls)), patch.object(
                self.h, "trace", side_effect=lambda event, **data: events.append((event, data))):
            with self.assertRaises(self.h.BudgetExceeded):
                self.h.run_agent("turn", self.h.REVIEWER_SYSTEM, tools or list(self.h.TOOL_SCOPE.get()), label=label)
        return ran, [data for event, data in events if event == "tool"]

    def test_reads_are_not_run_once_a_call_before_them_stopped_the_run(self):
        ran, shown = self.stopped_turn([self.read_call("r", 0), self.dir_call("d")], stops={"d"})
        self.assertEqual(ran, ["d"])                        # the other call ran first, and the read not at all
        self.assertEqual(shown[0]["chars"], len(NOT_RUN))
        self.assertTrue(shown[0]["failed"] and shown[1]["failed"])

    def test_a_stop_among_parallel_calls_skips_every_read_after_them(self):
        ran, shown = self.stopped_turn([self.read_call("r0", 0), self.read_call("r1", 1), self.dir_call("a"),
                                        self.dir_call("b")], stops={"a"})
        self.assertCountEqual(ran, ["a", "b"])              # the parallel calls all run, and no read
        self.assertEqual([row["chars"] for row in shown[:2]], [len(NOT_RUN)] * 2)

    def test_a_stop_during_the_reads_ends_the_run_once_every_read_is_recorded(self):
        ran, shown = self.stopped_turn([self.dir_call("a"), self.read_call("r0", 0), self.read_call("r1", 1)],
                                       stops={"r0"})
        self.assertEqual(ran[0], "a")
        self.assertCountEqual(ran, ["a", "r0", "r1"])       # parallel reads all run
        self.assertEqual([(row["tool"], row["failed"]) for row in shown],
                         [("list_dir", False), ("read_evidence", True), ("read_evidence", False)])

    def test_a_turn_of_only_reads_that_stops_ends_the_run(self):
        ran, shown = self.stopped_turn([self.read_call("r0", 0)], stops={"r0"})
        self.assertEqual(ran, ["r0"])
        self.assertTrue(shown[0]["failed"])

    def test_an_agent_without_evidence_tools_runs_an_evidence_call_in_order(self):
        # To such an agent the call is an unknown tool, so its turn runs one call at a time.
        ran, shown = self.stopped_turn([self.read_call("r", 0), self.dir_call("a"), self.dir_call("b")],
                                       stops={"a"}, tools=["read_file", "list_dir"], label="worker")
        self.assertEqual(ran, ["r", "a"])
        self.assertEqual(shown[2]["chars"], len(NOT_RUN))

    def test_the_agent_loop_charges_the_calls_beside_a_read(self):
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 3000}]
        for n in range(8):
            (Path(self.h.WORKSPACE) / f"e{n}").mkdir(parents=True, exist_ok=True)
        seen, real = [], self.h.page_fits

        def spy(text, tool_name):
            seen.append(self.h.EVIDENCE_TURN.get())
            return real(text, tool_name)

        def model(messages, tools, max_tokens=4096, extras=None):
            if any(m["role"] == "tool" for m in messages):
                return self.h.Reply("PASS", [])
            return self.h.Reply("", [{"id": "read", "name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'}]
                                + [{"id": f"dir{n}", "name": "list_dir", "arguments": json.dumps({"path": f"e{n}"})}
                                   for n in range(8)])
        with patch.object(self.h, "call_model", side_effect=model), patch.object(self.h, "page_fits", side_effect=spy):
            self.assertEqual(self.h.review("task", "answer", "max"), "PASS")
        reads, words, others = seen[0]
        self.assertEqual((reads, len(others)), (1, 8))
        self.assertGreater(words, 8 * 60)               # the eight calls and their envelopes

    def test_the_agent_loop_charges_the_reads_only_the_start_and_end_of_the_turns_own_words(self):
        # The rest of a reviewer turn's text and thoughts is fit_exchange's to keep or cut once it has
        # weighed the pages beside them, so the reads are charged for the words only as quieter() cuts
        # them, and for every other call and envelope in full. A think call with another key is charged
        # as the model wrote it, key and all, beside the error its tool answers with.
        self.budget.observations = [{"agent": "worker", "tool": "read_file", "arguments": "{}", "result": "x" * 3000}]
        seen, real = [], self.h.page_fits

        def spy(text, tool_name):
            seen.append(self.h.EVIDENCE_TURN.get())
            return real(text, tool_name)
        text, plan = (WORDS * 40)[:2000], (WORDS * 40)[:2000]
        for case, arguments, freed in (("a long thought", {"thought": (WORDS * 60)[:3000]}, 4000),
                                       ("another key", {"thought": (WORDS * 2)[:100], "plan": plan}, 1700)):
            with self.subTest(case=case):
                seen.clear()
                calls = [{"id": "read", "name": "read_evidence", "arguments": '{"index": 0, "offset": 0}'},
                         {"id": "t", "name": "think", "arguments": json.dumps(arguments)},
                         {"id": "dir", "name": "list_dir", "arguments": json.dumps({"path": "."})}]
                answered = []

                def model(messages, tools, max_tokens=4096, extras=None, calls=calls, answered=answered):
                    if any(m["role"] == "tool" for m in messages):
                        answered.extend(m for m in messages if m.get("tool_call_id") == "t")
                        return self.h.Reply("PASS", [])
                    return self.h.Reply(text, calls)
                with patch.object(self.h, "call_model", side_effect=model), patch.object(self.h, "page_fits", side_effect=spy):
                    self.assertEqual(self.h.review("task", "answer", "max"), "PASS")
                reads, words, others = seen[0]
                head = {"role": "assistant", "content": text, "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls[1:]]}
                envelopes = answered + [{"role": "tool", "tool_call_id": "dir", "content": ""}]
                self.assertEqual((reads, len(others), len(answered)), (1, 1, 1))
                self.assertEqual(words, self.h.prompt_size([self.h.quieter(head)] + envelopes, []))
                self.assertLess(words, self.h.prompt_size([head] + envelopes, []) - freed)
                if "plan" in arguments:                                   # charged as written, not as its thought alone
                    self.assertGreater(words, self.h.prompt_size([self.h.quieter(head, as_written=False)] + envelopes, []) + len(plan))

    def test_index_entries_say_enough_to_choose_a_record(self):
        self.budget.observations[3] = {"agent": "worker", "tool": "run_shell",
                                       "arguments": json.dumps({"command": "pytest"}),
                                       "result": "DENIED: the operator did not approve this action."}
        self.enable_evidence()
        items = {item["index"]: item for item in json.loads(self.h.list_evidence(0))["items"]}
        self.assertEqual(items[3]["arguments"], '{"command": "pytest"}')
        self.assertTrue(items[3]["failed"])
        self.assertFalse(items[0]["failed"])
        self.assertEqual(items[0]["result_chars"], 320)

    def test_small_review_keeps_complete_inline_evidence(self):
        self.budget.observations = self.budget.observations[:1]
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.h.review("review fixture", "answer", "xhigh")
        brief = agent.call_args.args[0]
        self.assertEqual(json.loads(brief.split("\n\n[Runtime-observed tool activity]\n", 1)[1]),
                         self.budget.observations)

    def test_evidence_tools_are_not_coordinator_or_worker_capabilities(self):
        for name in ("list_evidence", "read_evidence"):
            self.assertNotIn(name, self.h.ORCHESTRATOR_TOOLS)
            self.assertNotIn(name, self.h.WORKER_TOOLS)
            tool = self.h.REGISTRY[name]
            self.assertFalse(tool.needs_approval)
            self.assertTrue(tool.parallel)
            self.assertNotEqual(tool.fn, self.h.write_file)
        self.assertTrue(self.h.list_evidence(0).startswith("ERROR:"))
        self.assertTrue(self.h.read_evidence(0, 0).startswith("ERROR:"))

    def test_index_pages_are_bounded_and_cover_every_record(self):
        self.enable_evidence()
        offset, indices = 0, []
        with patch.object(self.h, "MAX_TOOL_CHARS", 512):
            while offset is not None:
                text = self.h.list_evidence(offset)
                self.assertLessEqual(len(text.encode("utf-8")), 512)
                page = json.loads(text)
                indices.extend(item["index"] for item in page["items"])
                self.assertEqual(page["total_records"], 45)
                self.assertNotIn("result", page["items"][0])
                if page["next_offset"] is not None:
                    self.assertGreater(page["next_offset"], offset)
                offset = page["next_offset"]
        self.assertEqual(indices, list(range(45)))

    def test_json_string_surrogates_can_be_indexed_and_read(self):
        self.budget.observations = [{"agent": "worker\ud800", "tool": "read_file",
                                     "arguments": '{"path":"\udfff"}', "result": "Retained \ud800 text"}]
        self.enable_evidence()
        self.assertEqual(json.loads(self.h.list_evidence(0))["items"][0]["agent"], "worker\ud800")
        page = json.loads(self.h.read_evidence(0, 0))
        self.assertEqual(json.loads(page["content"]), self.budget.observations[0])
        self.assertIsNone(page["next_offset"])
        with patch.object(self.h, "run_agent", return_value="PASS") as agent:
            self.h.review("review fixture", "answer", "xhigh")
        activity = agent.call_args.args[0].split("\n\n[Runtime-observed tool activity]\n", 1)[1]
        self.assertEqual(json.loads(activity), self.budget.observations)

    def test_record_pages_preserve_unicode_and_json_without_tool_clipping(self):
        self.budget.observations[0]["arguments"] = json.dumps({"content": "漢\\\"\t" * 7000}, ensure_ascii=False)
        self.enable_evidence()
        offset, chunks = 0, []
        while offset is not None:
            call = {"name": "read_evidence", "arguments": json.dumps({"index": 0, "offset": offset})}
            text = self.h.execute(call, self.h.REGISTRY, Counter())
            self.assertLessEqual(len(text.encode("utf-8")), self.h.MAX_TOOL_CHARS)
            page = json.loads(text)
            self.assertEqual(page["offset"], offset)
            chunks.append(page["content"])
            if page["next_offset"] is not None:
                self.assertGreater(page["next_offset"], offset)
                self.assertEqual(page["next_offset"], offset + len(page["content"]))
            offset = page["next_offset"]
        self.assertEqual(json.loads("".join(chunks)), self.budget.observations[0])

    def test_tiny_pages_fail_instead_of_returning_stalled_cursors(self):
        self.enable_evidence()
        total = len(json.dumps(self.budget.observations[0], ensure_ascii=False))
        empty = json.dumps({"index": 0, "offset": 0, "total_chars": total,
                            "content": "", "next_offset": 0}, ensure_ascii=False)
        with patch.object(self.h, "MAX_TOOL_CHARS", len(empty.encode("utf-8"))):
            self.assertTrue(self.h.read_evidence(0, 0).startswith("ERROR:"))

    def test_empty_index_and_terminal_record_cursor_are_complete(self):
        self.enable_evidence()
        total = len(json.dumps(self.budget.observations[0], ensure_ascii=False))
        page = json.loads(self.h.read_evidence(0, total))
        self.assertEqual(page["content"], "")
        self.assertIsNone(page["next_offset"])
        self.h.REVIEW_EVIDENCE.set(())
        self.assertEqual(json.loads(self.h.list_evidence(0)),
                         {"total_records": 0, "items": [], "next_offset": None})

    def test_concurrent_reviews_do_not_share_snapshots(self):
        barrier = threading.Barrier(2)

        def inspect(*args, **kwargs):
            barrier.wait(timeout=2)
            row = json.loads(json.loads(self.h.read_evidence(0, 0))["content"])
            return row["result"]

        def review(tag):
            budget = self.h.RunBudget(self.h.EFFORTS["xhigh"])
            budget.observations = [{**self.budget.observations[0], "result": tag}]
            token = self.h.BUDGET.set(budget)
            scope = self.h.TOOL_SCOPE.set(("read_evidence", "list_evidence"))
            try:
                result = self.h.review(tag, "answer", "xhigh")
                self.assertIsNone(self.h.REVIEW_EVIDENCE.get())
                return result
            finally:
                self.h.TOOL_SCOPE.reset(scope)
                self.h.BUDGET.reset(token)

        with patch.object(self.h, "run_agent", side_effect=inspect), ThreadPoolExecutor(2) as pool:
            tasks = [pool.submit(review, tag) for tag in ("first", "second")]
            self.assertEqual([task.result(timeout=3) for task in tasks], ["first", "second"])

    def test_invalid_cursors_are_rejected(self):
        self.enable_evidence()
        for offset in (-1, 46, True, "0"):
            self.assertTrue(self.h.list_evidence(offset).startswith("ERROR:"))
        for index, offset in ((-1, 0), (45, 0), (True, 0), (0, -1), (0, True), (0, 1000000)):
            self.assertTrue(self.h.read_evidence(index, offset).startswith("ERROR:"))

    def test_review_snapshot_is_stable_and_resets_on_exception(self):
        old = self.h.REVIEW_EVIDENCE.get()
        original = dict(self.budget.observations[0])

        def inspect(*args, **kwargs):
            snapshot = self.h.REVIEW_EVIDENCE.get()
            self.budget.observations[0]["result"] = "later mutation"
            self.assertEqual(snapshot[0], original)
            raise RuntimeError("fixture reviewer failure")

        with patch.object(self.h, "run_agent", side_effect=inspect):
            with self.assertRaisesRegex(RuntimeError, "fixture reviewer failure"):
                self.h.review("review fixture", "answer", "xhigh")
        self.assertIs(self.h.REVIEW_EVIDENCE.get(), old)

    def test_evidence_access_requires_scope_and_honors_shared_deadline(self):
        self.enable_evidence()
        scope = self.h.TOOL_SCOPE.set(("read_file",))
        try:
            self.assertTrue(self.h.list_evidence(0).startswith("ERROR:"))
            self.assertTrue(self.h.read_evidence(0, 0).startswith("ERROR:"))
        finally:
            self.h.TOOL_SCOPE.reset(scope)
        self.budget.deadline = time.monotonic() - 1
        with self.assertRaises(self.h.BudgetExceeded):
            self.h.list_evidence(0)
        with self.assertRaises(self.h.BudgetExceeded):
            self.h.read_evidence(0, 0)

    def test_paging_retains_incomplete_markers_and_does_not_mutate_history(self):
        self.budget.observations[0]["result"] = self.h.clip("fixture output " * 100, 32)
        self.enable_evidence()
        original = json.dumps(self.budget.observations)
        page = json.loads(self.h.read_evidence(0, 0))
        row = json.loads(page["content"])
        self.assertIn("characters clipped", row["result"])
        self.assertEqual(json.dumps(self.budget.observations), original)

    def test_a_call_nested_too_deep_to_read_is_answered_not_raised(self):
        # json.loads raises RecursionError, not ValueError, on arguments nested deeper than the stack
        # holds: on Windows from about 990 levels on Python 3.11, and from about 9,600 levels of
        # objects and 11,300 of arrays on 3.14. The call is answered with an error the model can act
        # on, and is not counted as one that ran.
        seen = Counter()
        with self.nested_too_deep():
            result = self.h.execute({"name": "read_file", "arguments": "[" * 1000}, self.h.REGISTRY, seen)
        self.assertEqual(result, self.h.TOO_DEEP)
        self.assertEqual(seen, Counter())

    def test_a_run_goes_on_after_a_call_nested_too_deep_to_read(self):
        # Raised out of execute(), the error ended the run, and a reviewer's ended the run it reviewed.
        for agent, tool in (("main", "read_file"), ("reviewer", "read_evidence")):
            with self.subTest(agent=agent):
                replies = iter([self.h.Reply("", [{"id": "deep", "name": tool, "arguments": "[" * 1000}]),
                                self.h.Reply("PASS", [])])
                told = []

                def model(messages, tools, max_tokens=4096, extras=None, replies=replies, told=told):
                    told.extend(m["content"] for m in messages if m["role"] == "tool")
                    return next(replies)
                with self.nested_too_deep(), patch.object(self.h, "call_model", side_effect=model):
                    if agent == "main":
                        answer = self.h.run_agent("check it", "system", ["read_file"], effort="low")
                    else:
                        answer = self.h.review("T" * 100, "A" * 100, "xhigh")
                self.assertEqual(answer, "PASS")
                self.assertEqual(told, [self.h.TOO_DEEP])

    def test_a_call_whose_arguments_its_approver_cannot_write_out_is_answered_not_raised(self):
        # Arguments nested deep enough can parse and then not be written again, as every approver
        # (app/server.py, code_cli.py, deliver.py) writes them to ask: on Windows, from about 10,400
        # levels of arrays and 6,200 of objects on Python 3.14, whose json.dumps needs more stack than
        # json.loads, and in the last level or two json.loads reads on 3.11, as an approver writes
        # them a few frames deeper. The call does not run, is answered with an error, and is counted,
        # as a denied call is.
        ran, seen = [], Counter()
        tool = self.h.Tool("demo__echo", "echo", {"type": "object"}, lambda **args: ran.append(args) or "ran",
                           needs_approval=True, strict=False)          # as mcp_bridge registers a tool

        def operator(name, args):                 # an approver, which writes the arguments out to ask
            if "nested" in args:                  # and cannot, as json.dumps cannot where they are too deep
                raise RecursionError("maximum recursion depth exceeded while encoding a JSON object")
            return True
        with patch.object(self.h, "AUTO_APPROVE", False), patch.object(self.h, "ask_operator", operator):
            results = [self.h.execute({"name": "demo__echo", "arguments": arguments}, {"demo__echo": tool}, seen)
                       for arguments in ('{"nested": [[1]]}', '{"flat": 1}')]
        self.assertEqual(results, [self.h.TOO_DEEP, "ran"])
        self.assertEqual(list(seen.values()), [1, 1])            # each call counted once, the refused one too
        self.assertEqual(ran, [{"flat": 1}])

    def summariser_prompt(self, turns, review):
        """The prompt compact() sends the summariser to fold all of `turns`, during a review or not."""
        prompts = []

        def summariser(messages, tools, max_tokens=4096, extras=None):
            prompts.append(messages[0]["content"])
            return self.h.Reply("SUMMARY", [])
        token = self.h.EVIDENCE_PAGE.set((4000, 1333)) if review else None
        try:
            with patch.object(self.h, "call_model", side_effect=summariser):
                self.h.compact(turns, "", keep_recent=0)
        finally:
            if token is not None:
                self.h.EVIDENCE_PAGE.reset(token)
        return prompts[0]

    def test_compaction_shows_the_summariser_the_text_a_turn_sent_beside_its_calls(self):
        # The text comes first, then the calls as before; a turn with only calls or only text is
        # written as before. Another agent's text keeps at most 1,500 bytes, as each message does,
        # and a reviewer's here keeps all of it.
        text = "Decision: the bug is in parser.py line 42; next I patch it and rerun pytest."
        long = "Prüfe die nächste Datei, bevor ich antworte. " * 70                  # 3,290 bytes
        call = {"id": "c0", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "parser.py"}'}}
        bare = {"id": "c1", "type": "function", "function": {"name": "list_dir", "arguments": '{"path": "."}'}}
        last = {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "notes.md"}'}}
        turns = [{"role": "assistant", "content": text, "tool_calls": [call]},
                 {"role": "tool", "tool_call_id": "c0", "content": "def parse(x): return x[1:]"},
                 {"role": "assistant", "content": None, "tool_calls": [bare]},
                 {"role": "tool", "tool_call_id": "c1", "content": "parser.py"},
                 {"role": "assistant", "content": long, "tool_calls": [last]},
                 {"role": "tool", "tool_call_id": "c2", "content": "notes"},
                 {"role": "assistant", "content": "Done: parser.py is fixed."}]

        def dumped(value):
            return json.dumps(value, ensure_ascii=False)
        for review in (False, True):
            with self.subTest(review=review):
                lines = self.summariser_prompt(turns, review).split("\n\n", 1)[1].split("\n")
                self.assertEqual(lines[0], "assistant: " + dumped(text) + " " + dumped([call]))
                self.assertEqual(lines[2], "assistant: " + dumped([bare]))
                self.assertEqual(lines[-1], "assistant: " + dumped("Done: parser.py is fixed."))
                shown = self.h.clip_bytes(dumped(long), 10 ** 6 if review else 1500)
                self.assertIn("assistant: " + shown + " " + dumped([last]), "\n".join(lines))

    def test_text_beside_calls_takes_only_the_room_the_summariser_has_left(self):
        # Written at the cost of the rest, the text could push the transcript past the summariser's
        # prompt, which is then clipped and halved: eight reviewer turns of 2,000 characters, each
        # beside a 2,000-byte page, showed 5,932 or 7,087 bytes of their pages that way, where 12,032
        # fit without the text. The text takes only the room the rest leaves, every text cut to the
        # same bound, the longest that fits, and the rest is shown as it is without the text.
        limit = self.h.CONTEXT_WINDOW - min(4096, self.h.CONTEXT_WINDOW // 2) - 4096

        def history(turns, words):
            out = []
            for n in range(turns):
                body = "".join(f"tests/test_{n}_{m}.py passed\n" for m in range(76))
                page = self.h.json_text({"index": n, "offset": 0, "content": body, "next_offset": None,
                                         "total_chars": len(body)})
                out += [{"role": "assistant", "content": words, "tool_calls": [
                            {"id": f"r{n}", "type": "function", "function": {
                                "name": "read_evidence", "arguments": json.dumps({"index": n, "offset": 0})}}]},
                        {"role": "tool", "tool_call_id": f"r{n}", "content": page}]
            return out
        words = (WORDS * 30)[:2000]
        for review, turns in ((True, 8), (False, 12)):
            with self.subTest(review=review):
                bare = self.summariser_prompt(history(turns, None), review)
                worded = self.summariser_prompt(history(turns, words), review)
                part = worded.split("assistant: ", 2)[1].split(' [{"id": "r0"', 1)[0]
                self.assertEqual((part[:40], part[-40:]), (json.dumps(words)[:40], json.dumps(words)[-40:]))
                self.assertIn("[context clipped]", part)                 # cut, as the room is short
                self.assertEqual(worded.replace("assistant: " + part + " ", "assistant: "), bare)
                self.assertLessEqual(self.h.prompt_size([{"role": "user", "content": worded}], []), limit)
                longer = self.h.clip_bytes(json.dumps(words), len(part.encode("utf-8")) + 1)
                more = bare.replace('assistant: [{"id": "r', "assistant: " + longer + ' [{"id": "r')
                self.assertGreater(self.h.prompt_size([{"role": "user", "content": more}], []), limit)
        with self.subTest(review=True, turns=2):
            # Two reviewer turns of 8,000 characters: each text is cut to the reviewer's even share of
            # the room, a quarter for one message of four, though both would fit whole.
            essay = (WORDS * 110)[:8000]
            bare = self.summariser_prompt(history(2, None), True)
            instruction = bare[:bare.index("\n\n") + 2]
            per = (limit - self.h.prompt_size([{"role": "user", "content": instruction}], [])) // 4
            self.assertGreater(len(json.dumps(essay)), per)
            cut = self.h.clip_bytes(json.dumps(essay), per)
            self.assertEqual(self.summariser_prompt(history(2, essay), True),
                             bare.replace('assistant: [{"id": "r', "assistant: " + cut + ' [{"id": "r'))
            whole = bare.replace('assistant: [{"id": "r', "assistant: " + json.dumps(essay) + ' [{"id": "r')
            self.assertLessEqual(self.h.prompt_size([{"role": "user", "content": whole}], []), limit)
        with self.subTest(review=False, turns=20):
            # Twenty other-agent turns: the transcript does not fit even without the text, so no text
            # is shown and the prompt is the one without it.
            bare = self.summariser_prompt(history(20, None), False)
            self.assertEqual(self.summariser_prompt(history(20, words), False), bare)
            lines = [m["role"] + ": " + self.h.clip_bytes(json.dumps(m.get("tool_calls") or m.get("content"),
                                                                   ensure_ascii=False), 1500)
                     for m in history(20, None)]
            self.assertGreater(self.h.prompt_size([{"role": "user", "content": "\n".join(lines)}], []), limit)

    def test_compaction_writes_a_lone_surrogate_with_escapes(self):
        # clip_bytes cannot encode text holding a lone surrogate, so compaction raised on a turn of
        # text alone holding one, and showing the text beside calls would add the same failure. Each
        # such part is written with escapes instead, and only that part: the calls beside it are
        # written as before.
        call = {"id": "c0", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "Prüfe.md"}'}}
        turns = [{"role": "assistant", "content": "Prüfe \ud83d", "tool_calls": [call]},
                 {"role": "tool", "tool_call_id": "c0", "content": "ok"},
                 {"role": "assistant", "content": "Fertig \udc00"}]
        lines = self.summariser_prompt(turns, False).split("\n\n", 1)[1].split("\n")
        self.assertEqual(lines[0], "assistant: " + json.dumps("Prüfe \ud83d") + " "
                         + json.dumps([call], ensure_ascii=False))
        self.assertEqual(lines[-1], "assistant: " + json.dumps("Fertig \udc00"))


if __name__ == "__main__":
    unittest.main()
