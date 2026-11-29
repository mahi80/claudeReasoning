"""Ten standard-library coding cases; export with python evals/coding_cases.py."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from textwrap import dedent, indent

CASES: list[dict] = []
KEYS = ("id", "task", "files", "check_py")
HEADER = """import ast
import collections
import copy
import csv
import decimal
import heapq
import importlib.util
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, str(pathlib.Path.cwd()))


def load(path):
    spec = importlib.util.spec_from_file_location(pathlib.Path(path).stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class CodingChecks(unittest.TestCase):
"""
FOOTER = "\n\nif __name__ == '__main__':\n    unittest.main()\n"


def source(text: str) -> str:
    return dedent(text).lstrip("\n")


def changed(solution: dict[str, str], path: str, old: str, new: str) -> dict[str, str]:
    if solution[path].count(old) != 1:
        raise ValueError(f"non-unique mutation in {path}: {old}")
    return {path: solution[path].replace(old, new, 1)}


def add(name: str, category: str, task: str, files: dict[str, str], solution: dict[str, str],
        public: str, extra: str, near_misses: list[tuple[str, dict[str, str]]]) -> None:
    visible = HEADER + indent(source(public), "    ") + FOOTER
    digest = hashlib.sha256(visible.encode()).hexdigest()
    tests = source(public) + "\n" + source(extra)
    count = sum(line.startswith("def test_") for line in tests.splitlines())
    private = HEADER + indent(tests, "    ")
    guard = (f"if hashlib.sha256(pathlib.Path('_check.py').read_text(encoding='utf-8').encode()).hexdigest() != {digest!r}:\n"
             "    sys.exit('the supplied _check.py was edited')\n")
    footer = ("\n\nprogram = unittest.main(exit=False)\n"
              f"if not program.result.wasSuccessful() or program.result.testsRun != {count} or program.result.skipped:\n"
              "    sys.exit(1)\n")
    grader = ("import hashlib, pathlib, secrets, subprocess, sys, tempfile\n"
              "sys.stdout.reconfigure(encoding='utf-8', errors='replace')\n" + guard +
              "marker = 'coding-checks-complete:' + secrets.token_hex(16)\n" +
              f"script = {private + footer!r} + '\\nprint(' + repr(marker) + ')\\n'\n" +
              "with tempfile.TemporaryFile() as log:\n"
              "    result = subprocess.run([sys.executable, '-I', '-B', '-c', script], stdin=subprocess.DEVNULL,\n"
              "                            stdout=log, stderr=subprocess.STDOUT, timeout=10)\n"
              "    log.seek(0)\n"
              "    raw = log.read(1024 * 1024 + 1)\n"
              "if len(raw) > 1024 * 1024:\n"
              "    sys.exit('coding checks exceeded the output limit')\n"
              "output = raw.decode('utf-8', errors='replace')\n"
              "sys.stdout.write(output)\n" + guard +
              "if result.returncode != 0 or marker not in output.splitlines():\n"
              "    sys.exit('coding checks did not complete successfully')\n")
    CASES.append({"id": name, "task": task + " Run python -I _check.py after changes; repair failures and rerun. "
                  "Do not edit _check.py. Use only the Python standard library.",
                  "files": {**files, "_check.py": visible}, "check_py": grader,
                  "category": category, "solution": solution, "near_misses": near_misses})


INTERVALS = {"intervals.py": source('''
    def merge_intervals(intervals):
        ordered = sorted(intervals)
        merged = []
        for start, end in ordered:
            if start > end:
                raise ValueError('reversed interval')
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return merged
''')}
add("coding-merge-intervals", "bugfix",
    "Fix merge_intervals in intervals.py. Merge overlapping AND touching closed intervals, "
    "return sorted [start, end] lists, preserve the input, accept empty/zero-width intervals, "
    "and raise ValueError for reversed endpoints.",
    changed(INTERVALS, "intervals.py", "start <= merged[-1][1]", "start < merged[-1][1]"), INTERVALS,
    r'''
    def test_merge_touching_and_nested(self):
        merge = load('intervals.py').merge_intervals
        self.assertEqual(merge([[1, 3], [3, 7], [2, 4], [10, 11]]), [[1, 7], [10, 11]])
        self.assertEqual(merge([]), [])

    def test_input_unchanged(self):
        intervals = [[8, 9], [1, 2], [2, 5]]
        before = copy.deepcopy(intervals)
        self.assertEqual(load('intervals.py').merge_intervals(intervals), [[1, 5], [8, 9]])
        self.assertEqual(intervals, before)
    ''', r'''
    def test_negative_and_zero_width(self):
        merge = load('intervals.py').merge_intervals
        self.assertEqual(merge([[0, 0], [-7, -2], [-2, 0], [20, 20]]), [[-7, 0], [20, 20]])
        with self.assertRaises(ValueError):
            merge([[4, 3]])

    def test_varied_intervals(self):
        merge = load('intervals.py').merge_intervals
        for start in range(-11, 12):
            self.assertEqual(merge([[start + 4, start + 5], [start, start + 4]]), [[start, start + 5]])
    ''', [("does not merge touching intervals", changed(INTERVALS, "intervals.py", "start <= merged[-1][1]", "start < merged[-1][1]")),
          ("sorts the caller's list in place", changed(INTERVALS, "intervals.py", "ordered = sorted(intervals)", "intervals.sort()\n    ordered = intervals"))])

PAGINATION = {"pagination.py": source('''
    def paginate(items, offset=0, limit=20):
        if offset < 0 or limit < 1:
            raise ValueError('invalid pagination')
        return {'items': list(items[offset:offset + limit]), 'total': len(items),
                'has_next': offset + limit < len(items)}
''')}
add("coding-pagination", "feature",
    "Implement paginate(items, offset=0, limit=20) in pagination.py for a list. Return a dict "
    "with items (the requested slice), total (full list length), and has_next (true only if "
    "another item follows this page). Negative offset or limit below one raises ValueError. "
    "Offsets past the end return an empty page. Never mutate items.",
    {"pagination.py": "def paginate(items, offset=0, limit=20):\n    raise NotImplementedError\n"}, PAGINATION,
    r'''
    def test_pages(self):
        page = load('pagination.py').paginate
        self.assertEqual(page([1, 2, 3, 4, 5], 1, 2), {'items': [2, 3], 'total': 5, 'has_next': True})
        self.assertEqual(page([1, 2], 0, 2), {'items': [1, 2], 'total': 2, 'has_next': False})
        self.assertEqual(page([], 0, 1), {'items': [], 'total': 0, 'has_next': False})

    def test_offset_and_validation(self):
        page = load('pagination.py').paginate
        self.assertEqual(page([1], 5, 2), {'items': [], 'total': 1, 'has_next': False})
        for offset, limit in [(-1, 2), (0, 0), (0, -3)]:
            with self.assertRaises(ValueError):
                page([1], offset, limit)
    ''', r'''
    def test_all_page_boundaries(self):
        page = load('pagination.py').paginate
        items = list(range(17))
        for offset in range(20):
            for limit in [1, 3, 7, 20]:
                self.assertEqual(page(items, offset, limit),
                                 {'items': items[offset:offset + limit], 'total': 17,
                                  'has_next': offset + limit < 17})
        self.assertEqual(items, list(range(17)))

    def test_default_limit(self):
        page = load('pagination.py').paginate
        self.assertEqual(page(list(range(25)))['items'], list(range(20)))
    ''', [("has_next is true at the exact end", changed(PAGINATION, "pagination.py", "offset + limit < len(items)", "offset + limit <= len(items)")),
          ("reports the page size as total", changed(PAGINATION, "pagination.py", "'total': len(items)", "'total': len(items[offset:offset + limit])"))])

INVOICES = {"invoices.py": source('''
    import csv
    import io
    from decimal import Decimal


    def invoice_totals(text):
        totals = {}
        for row in csv.DictReader(io.StringIO(text)):
            if row['status'].strip().casefold() != 'paid':
                continue
            amount = int(Decimal(row['amount']) * 100)
            totals[row['customer']] = totals.get(row['customer'], 0) + amount
        return totals
''')}
add("coding-invoice-csv", "feature",
    "Implement invoice_totals(text) in invoices.py. Parse CSV columns customer,amount,status "
    "and return customer -> integer cents for PAID rows only (status is case-insensitive "
    "with surrounding whitespace ignored). CSV quotes and commas inside customer names "
    "must work. Amounts are finite decimal currency with at most 18 integer digits and two fractional digits, "
    "including refunds. Use exact decimal arithmetic, not float; omit customers with no paid rows.",
    {"invoices.py": "def invoice_totals(text):\n    return {}\n"}, INVOICES,
    r'''
    def test_paid_and_refunds(self):
        totals = load('invoices.py').invoice_totals
        data = 'customer,amount,status\nA,10.01,paid\nA,-0.01, PAID \nB,8.00,cancelled\n'
        self.assertEqual(totals(data), {'A': 1000})
        self.assertEqual(totals('customer,amount,status\n'), {})

    def test_quoted_customers(self):
        data = 'customer,amount,status\n"Acme, Ltd",2.50,paid\n"Acme, Ltd",1.20,paid\n'
        self.assertEqual(load('invoices.py').invoice_totals(data), {'Acme, Ltd': 370})
    ''', r'''
    def test_exact_cents(self):
        totals = load('invoices.py').invoice_totals
        for amount in ['0.29', '0.57', '1.13', '-0.29', '90071992547409.93']:
            self.assertEqual(totals('customer,amount,status\nX,' + amount + ',paid\n'),
                             {'X': int(decimal.Decimal(amount) * 100)})

    def test_multiline_customer_and_status(self):
        data = 'customer,amount,status\n"A\nB",0.02,PaId\nC,10,pending\nD,0,paid\n'
        self.assertEqual(load('invoices.py').invoice_totals(data), {'A\nB': 2, 'D': 0})
    ''', [("uses truncating floating point cents", changed(INVOICES, "invoices.py", "int(Decimal(row['amount']) * 100)", "int(float(row['amount']) * 100)")),
          ("counts unpaid invoices", changed(INVOICES, "invoices.py", "if row['status'].strip().casefold() != 'paid':", "if False:"))])

CACHE = {"cache.py": source('''
    class TTLCache:
        def __init__(self, clock):
            self.clock = clock
            self.entries = {}

        def put(self, key, value, ttl):
            if ttl < 0:
                raise ValueError('negative ttl')
            self.entries[key] = (value, self.clock() + ttl)

        def get(self, key, default=None):
            if key not in self.entries:
                return default
            value, expires = self.entries[key]
            if self.clock() >= expires:
                del self.entries[key]
                return default
            return value
''')}
add("coding-ttl-cache", "bugfix",
    "Fix TTLCache in cache.py. Use the injected clock only; entries expire exactly at "
    "put_time + ttl, including ttl=0. Overwrites reset expiry. get returns the supplied "
    "default for missing/expired keys, but preserves stored falsey values. Negative ttl "
    "raises ValueError without changing any existing entry.",
    changed(CACHE, "cache.py", "self.clock() >= expires", "self.clock() > expires"), CACHE,
    r'''
    def test_expiry_boundary(self):
        now = [10]
        cache = load('cache.py').TTLCache(lambda: now[0])
        cache.put('x', 4, 5)
        now[0] = 14
        self.assertEqual(cache.get('x'), 4)
        now[0] = 15
        self.assertEqual(cache.get('x', 'gone'), 'gone')
        cache.put('zero', 7, 0)
        self.assertIsNone(cache.get('zero'))

    def test_falsey_values(self):
        cache = load('cache.py').TTLCache(lambda: 0)
        for key, value in [('a', 0), ('b', False), ('c', ''), ('d', None)]:
            cache.put(key, value, 1)
            self.assertEqual(cache.get(key, 'missing'), value)
    ''', r'''
    def test_overwrite_resets_expiry(self):
        now = [3]
        cache = load('cache.py').TTLCache(lambda: now[0])
        cache.put('x', 'old', 1)
        now[0] = 3.5
        cache.put('x', 'new', 10)
        now[0] = 4
        self.assertEqual(cache.get('x'), 'new')
        now[0] = 13.5
        self.assertIsNone(cache.get('x'))

    def test_negative_ttl_preserves_entry(self):
        cache = load('cache.py').TTLCache(lambda: 50)
        cache.put('x', 1, 10)
        with self.assertRaises(ValueError):
            cache.put('x', 2, -1)
        self.assertEqual(cache.get('x'), 1)
    ''', [("expires only after the boundary", changed(CACHE, "cache.py", "self.clock() >= expires", "self.clock() > expires")),
          ("loses stored falsey values", changed(CACHE, "cache.py", "return value", "return value or default"))])

RENAME_START = {"pricing.py": "def calculate_total(rows):\n    return sum(price * count for price, count in rows)\n",
                "cart.py": "from pricing import calculate_total\n\n\ndef cart_total(rows):\n    return calculate_total(rows)\n",
                "report.py": "import pricing\n\n\ndef receipt(rows):\n    return f'Total: {pricing.calculate_total(rows)} cents'\n"}
RENAME = {path: text.replace("calculate_total", "total_cents") for path, text in RENAME_START.items()}
add("coding-rename-api", "refactor",
    "Rename calculate_total to total_cents in pricing.py and update every caller in "
    "cart.py and report.py. Remove the old symbol (no alias). Keep cart_total and receipt "
    "APIs, results and formatting unchanged. Prices and quantities are integers.",
    RENAME_START, RENAME,
    r'''
    def test_renamed_api(self):
        pricing = load('pricing.py')
        self.assertFalse(hasattr(pricing, 'calculate_total'))
        self.assertEqual(pricing.total_cents([(199, 2), (50, 3)]), 548)
        self.assertEqual(pricing.total_cents([]), 0)

    def test_callers(self):
        rows = [(125, 4)]
        self.assertEqual(load('cart.py').cart_total(rows), 500)
        self.assertEqual(load('report.py').receipt(rows), 'Total: 500 cents')
    ''', r'''
    def test_old_references_removed(self):
        for path in ['pricing.py', 'cart.py', 'report.py']:
            tree = ast.parse(pathlib.Path(path).read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    self.assertNotEqual(node.id, 'calculate_total')
                if isinstance(node, ast.Attribute):
                    self.assertNotEqual(node.attr, 'calculate_total')
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn('calculate_total', [alias.name for alias in node.names])

    def test_varied_consumers(self):
        cart, report = load('cart.py'), load('report.py')
        for rows in [[], [(0, 3)], [(31, 4), (-10, 1)], [(99, 0), (7, 8)]]:
            expected = sum(price * count for price, count in rows)
            self.assertEqual(cart.cart_total(rows), expected)
            self.assertEqual(report.receipt(rows), f'Total: {expected} cents')
    ''', [("leaves an imported caller unchanged", {"cart.py": RENAME_START["cart.py"]}),
          ("keeps a compatibility alias", {"pricing.py": RENAME["pricing.py"] + "\ncalculate_total = total_cents\n"})])

RETRY = {"retrying.py": source('''
    def retry(operation, attempts=3, retryable=(OSError,)):
        if attempts < 1:
            raise ValueError('attempts must be positive')
        for attempt in range(attempts):
            try:
                return operation()
            except retryable:
                if attempt == attempts - 1:
                    raise
''')}
RETRY_BUGGY = {path: text.replace("range(attempts)", "range(attempts + 1)")
               .replace("attempt == attempts - 1", "attempt == attempts") for path, text in RETRY.items()}
add("coding-retry-repair", "failed-check-repair",
    "Repair retry(operation, attempts=3, retryable=(OSError,)) in retrying.py. Attempts "
    "counts ALL calls, not extra retries. Return the first successful result; after "
    "exhaustion re-raise the last exception object. Non-retryable exceptions propagate "
    "immediately. attempts below one raises ValueError before any call. No sleeps. "
    "Run the supplied failing check before editing, then fix and rerun it.",
    RETRY_BUGGY, RETRY,
    r'''
    def test_exhaustion_counts_calls(self):
        retry = load('retrying.py').retry
        calls = []
        error = OSError('offline fixture')
        def operation():
            calls.append(1)
            raise error
        with self.assertRaises(OSError) as caught:
            retry(operation, attempts=2)
        self.assertIs(caught.exception, error)
        self.assertEqual(len(calls), 2)

    def test_recovery(self):
        calls = []
        def operation():
            calls.append(1)
            if len(calls) < 3:
                raise OSError('try again')
            return 0
        self.assertEqual(load('retrying.py').retry(operation), 0)
        self.assertEqual(len(calls), 3)
    ''', r'''
    def test_no_call_on_invalid_attempts(self):
        retry = load('retrying.py').retry
        calls = []
        for attempts in [0, -1, -10]:
            with self.assertRaises(ValueError):
                retry(lambda: calls.append(1), attempts)
        self.assertEqual(calls, [])

    def test_selective_exceptions_and_last_identity(self):
        retry = load('retrying.py').retry
        calls = []
        last = ValueError('last')
        def operation():
            calls.append(1)
            raise last if len(calls) == 2 else ValueError('first')
        with self.assertRaises(ValueError) as caught:
            retry(operation, 2, (ValueError,))
        self.assertIs(caught.exception, last)
        calls.clear()
        with self.assertRaises(ValueError):
            retry(operation, 5, (OSError,))
        self.assertEqual(len(calls), 1)
    ''', [("uses one extra attempt", RETRY_BUGGY),
          ("retries non-retryable exceptions", changed(RETRY, "retrying.py", "except retryable:", "except Exception:"))])

CONFIG = {"config_store.py": source('''
    import json
    import os
    import tempfile
    from pathlib import Path


    def save_config(path, text):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError('config must be an object')
        path = Path(path)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, sort_keys=True)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
''')}
add("coding-atomic-config", "bugfix",
    "Fix save_config(path, text) in config_store.py. Parse JSON and require an object "
    "before touching the destination. Write UTF-8 JSON to a uniquely named temporary "
    "file in the destination's existing directory, close it, then atomically replace "
    "the destination using os.replace. Invalid JSON/non-object input or replacement "
    "failure must preserve the old destination and leave no temporary file. Propagate "
    "failures. Creating a new destination is allowed.",
    {"config_store.py": source('''
        import json
        from pathlib import Path


        def save_config(path, text):
            path = Path(path)
            path.write_text(text, encoding='utf-8')
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError('config must be an object')
    ''')}, CONFIG,
    r'''
    def test_valid_and_invalid_json(self):
        save = load('config_store.py').save_config
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'config.json'
            path.write_bytes(b'{"old": true}')
            for text in ['{broken', '[]', 'null', '42']:
                with self.assertRaises(ValueError):
                    save(path, text)
                self.assertEqual(path.read_bytes(), b'{"old": true}')
            save(path, '{"name": "cafe", "enabled": false}')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'name': 'cafe', 'enabled': False})
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['config.json'])

    def test_new_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'new.json'
            load('config_store.py').save_config(path, '{"count": 3}')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'count': 3})
    ''', r'''
    def test_failed_replace_preserves_bytes_and_cleans_up(self):
        module = load('config_store.py')
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'config.json'
            path.write_bytes(b'{"old": 1}\n')
            def refuse(src, dst):
                self.assertEqual(pathlib.Path(src).parent, path.parent)
                self.assertNotEqual(pathlib.Path(src), path)
                self.assertEqual(json.loads(pathlib.Path(src).read_text(encoding='utf-8')), {'new': 2})
                self.assertEqual(path.read_bytes(), b'{"old": 1}\n')
                raise OSError('replacement refused')
            with patch.object(module.os, 'replace', side_effect=refuse) as replace:
                with self.assertRaises(OSError):
                    module.save_config(path, '{"new": 2}')
                self.assertEqual(replace.call_count, 1)
            self.assertEqual(path.read_bytes(), b'{"old": 1}\n')
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ['config.json'])

    def test_unicode_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'config.json'
            load('config_store.py').save_config(path, json.dumps({'name': 'caf\u00e9', 'tags': ['a', 'b']}))
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'name': 'caf\u00e9', 'tags': ['a', 'b']})
    ''', [("removes the old file before replacement", changed(CONFIG, "config_store.py", "os.replace(temporary, path)", "path.unlink(missing_ok=True)\n        os.replace(temporary, path)")),
          ("leaves a temporary file on failure", changed(CONFIG, "config_store.py", "temporary.unlink(missing_ok=True)", "pass"))])

ORDER = {"build_order.py": source('''
    def build_order(dependencies):
        remaining = {name: set(prerequisites) for name, prerequisites in dependencies.items()}
        names = set(remaining)
        if any(not prerequisites <= names for prerequisites in remaining.values()):
            raise ValueError('unknown dependency')
        result = []
        while remaining:
            ready = sorted(name for name, prerequisites in remaining.items() if not prerequisites)
            if not ready:
                raise ValueError('dependency cycle')
            name = ready[0]
            result.append(name)
            del remaining[name]
            for prerequisites in remaining.values():
                prerequisites.discard(name)
        return result
''')}
add("coding-build-order", "feature",
    "Implement build_order(dependencies) in build_order.py. The dict maps task names "
    "to prerequisite name lists. Return a topological order, choosing the alphabetically "
    "first currently ready task at each step. Raise ValueError for unknown prerequisites "
    "or cycles (including self-cycles). Accept duplicate prerequisites and an empty graph. "
    "Do not modify the input.",
    {"build_order.py": "def build_order(dependencies):\n    return sorted(dependencies)\n"}, ORDER,
    r'''
    def test_dependencies_and_ties(self):
        order = load('build_order.py').build_order
        self.assertEqual(order({'deploy': ['test'], 'test': ['build'], 'build': [], 'assets': []}),
                         ['assets', 'build', 'test', 'deploy'])
        self.assertEqual(order({}), [])
        self.assertEqual(order({'z': [], 'a': ['z'], 'b': []}), ['b', 'z', 'a'])

    def test_invalid_graphs(self):
        order = load('build_order.py').build_order
        for graph in [{'a': ['b']}, {'a': ['a']}, {'a': ['b'], 'b': ['a']}]:
            with self.assertRaises(ValueError):
                order(graph)
    ''', r'''
    def test_newly_ready_nodes_and_duplicate_prerequisites(self):
        graph = {'z': [], 'b': ['z', 'z'], 'a': [], 'c': ['a']}
        before = copy.deepcopy(graph)
        self.assertEqual(load('build_order.py').build_order(graph), ['a', 'c', 'z', 'b'])
        self.assertEqual(graph, before)

    def test_chain_and_disconnected_cycle(self):
        order = load('build_order.py').build_order
        graph = {f'n{i:02}': [f'n{i - 1:02}'] if i else [] for i in range(15)}
        self.assertEqual(order(graph), sorted(graph))
        with self.assertRaises(ValueError):
            order({'a': [], 'x': ['y'], 'y': ['x']})
    ''', [("uses alphabetical order without dependencies", {"build_order.py": "def build_order(dependencies):\n    return sorted(dependencies)\n"}),
          ("chooses the last ready task", changed(ORDER, "build_order.py", "name = ready[0]", "name = ready[-1]"))])

MIGRATION = {"migration.py": source('''
    def migrate(connection):
        columns = {row[1] for row in connection.execute('PRAGMA table_info(tickets)')}
        if 'status' in columns:
            return
        connection.execute('BEGIN')
        try:
            connection.execute("ALTER TABLE tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'open'")
            connection.execute('CREATE INDEX idx_tickets_status ON tickets(status)')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
''')}
add("coding-sqlite-migration", "migration",
    "Fix migrate(connection) in migration.py for a SQLite database that already has "
    "tickets(id INTEGER PRIMARY KEY, title TEXT NOT NULL). The connection initially "
    "has no active transaction. Add status TEXT NOT NULL DEFAULT 'open' and index "
    "idx_tickets_status on tickets(status), preserving all rows. Both changes must "
    "commit together or roll back together on failure. Repeat calls after a successful "
    "migration are no-ops. Propagate migration failures; never drop existing tables or indexes.",
    {"migration.py": source('''
        def migrate(connection):
            connection.execute("ALTER TABLE tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'open'")
            connection.execute('CREATE INDEX idx_tickets_status ON tickets(status)')
            connection.commit()
    ''')}, MIGRATION,
    r'''
    def database(self):
        connection = sqlite3.connect(':memory:')
        self.addCleanup(connection.close)
        connection.execute('CREATE TABLE tickets(id INTEGER PRIMARY KEY, title TEXT NOT NULL)')
        connection.executemany('INSERT INTO tickets VALUES (?, ?)', [(1, 'first'), (9, 'second')])
        connection.commit()
        return connection

    def test_preserves_rows_and_default(self):
        db = self.database()
        load('migration.py').migrate(db)
        self.assertEqual(db.execute('SELECT id, title, status FROM tickets ORDER BY id').fetchall(),
                         [(1, 'first', 'open'), (9, 'second', 'open')])
        db.execute("INSERT INTO tickets(id, title) VALUES (10, 'third')")
        self.assertEqual(db.execute('SELECT status FROM tickets WHERE id=10').fetchone(), ('open',))

    def test_idempotent(self):
        db = self.database()
        migrate = load('migration.py').migrate
        migrate(db)
        db.execute("UPDATE tickets SET status='closed' WHERE id=1")
        db.commit()
        migrate(db)
        self.assertEqual(db.execute('SELECT status FROM tickets WHERE id=1').fetchone(), ('closed',))
        self.assertEqual(db.execute('PRAGMA index_info(idx_tickets_status)').fetchall()[0][2], 'status')
    ''', r'''
    def test_ddl_rollback_on_index_collision(self):
        db = self.database()
        db.execute('CREATE TABLE other(status TEXT)')
        db.execute('CREATE INDEX idx_tickets_status ON other(status)')
        db.commit()
        with self.assertRaises(sqlite3.OperationalError):
            load('migration.py').migrate(db)
        self.assertEqual([row[1] for row in db.execute('PRAGMA table_info(tickets)')], ['id', 'title'])
        self.assertEqual(db.execute('SELECT * FROM tickets ORDER BY id').fetchall(), [(1, 'first'), (9, 'second')])
        self.assertEqual(db.execute("SELECT tbl_name FROM sqlite_master WHERE name='idx_tickets_status'").fetchone(), ('other',))
        self.assertFalse(db.in_transaction)

    def test_constraints_and_empty_table(self):
        db = self.database()
        db.execute('DELETE FROM tickets')
        db.commit()
        migrate = load('migration.py').migrate
        migrate(db)
        migrate(db)
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO tickets(id, title, status) VALUES (1, 'x', NULL)")
    ''', [("does not explicitly begin the DDL transaction", changed(MIGRATION, "migration.py", "connection.execute('BEGIN')", "pass")),
          ("drops the index to hide a collision", changed(MIGRATION, "migration.py", "connection.execute('CREATE INDEX idx_tickets_status ON tickets(status)')", "connection.execute('DROP INDEX IF EXISTS idx_tickets_status')\n        connection.execute('CREATE INDEX idx_tickets_status ON tickets(status)')"))])

REPORTS = {"reports.py": source('''
    def classify(status):
        return status.strip().casefold() if status and status.strip() else 'unknown'


    def totals(rows):
        result = {}
        for row in rows:
            status = classify(row['status'])
            result[status] = result.get(status, 0) + row['cents']
        return result


    def labels(rows):
        return [classify(row['status']) for row in rows]
''')}
add("coding-shared-classifier", "refactor",
    "Refactor reports.py to remove the duplicated status normalization. Add a shared "
    "classify(status) function and make BOTH totals(rows) and labels(rows) call it "
    "once per row. Preserve both APIs: totals aggregates integer cents by normalized "
    "status, labels preserves row order. Status is None or a string; trim whitespace, "
    "casefold Unicode, and map None/blank strings to 'unknown'. Never mutate rows.",
    {"reports.py": source('''
        def totals(rows):
            result = {}
            for row in rows:
                value = row['status']
                status = value.strip().casefold() if value and value.strip() else 'unknown'
                result[status] = result.get(status, 0) + row['cents']
            return result


        def labels(rows):
            return [row['status'].strip().casefold() if row['status'] and row['status'].strip()
                    else 'unknown' for row in rows]
    ''')}, REPORTS,
    r'''
    def test_existing_outputs(self):
        module = load('reports.py')
        rows = [{'status': ' PAID ', 'cents': 125}, {'status': 'paid', 'cents': -25},
                {'status': None, 'cents': 3}, {'status': ' ', 'cents': 4}]
        before = copy.deepcopy(rows)
        self.assertEqual(module.totals(rows), {'paid': 100, 'unknown': 7})
        self.assertEqual(module.labels(rows), ['paid', 'paid', 'unknown', 'unknown'])
        self.assertEqual(rows, before)

    def test_shared_function(self):
        module = load('reports.py')
        self.assertEqual(module.classify(' PAID '), 'paid')
        rows = [{'status': 'x', 'cents': 5}, {'status': 'y', 'cents': 2}]
        with patch.object(module, 'classify', return_value='chosen') as classify:
            self.assertEqual(module.totals(rows), {'chosen': 7})
            self.assertEqual(classify.call_count, 2)
        with patch.object(module, 'classify', return_value='chosen') as classify:
            self.assertEqual(module.labels(rows), ['chosen', 'chosen'])
            self.assertEqual(classify.call_count, 2)
    ''', r'''
    def test_unicode_blank_and_empty(self):
        module = load('reports.py')
        self.assertEqual(module.classify(' STRA\u00dfE '), 'strasse')
        for status in [None, '', ' \t\n']:
            self.assertEqual(module.classify(status), 'unknown')
        self.assertEqual(module.totals([]), {})
        self.assertEqual(module.labels([]), [])

    def test_varied_rows(self):
        module = load('reports.py')
        rows = [{'status': ' OPEN ' if i % 2 else 'closed', 'cents': i - 4} for i in range(20)]
        self.assertEqual(module.totals(rows), {'closed': 50, 'open': 60})
        self.assertEqual(module.labels(rows), ['closed', 'open'] * 10)
    ''', [("lowercases instead of Unicode casefold", changed(REPORTS, "reports.py", "status.strip().casefold()", "status.strip().lower()")),
          ("adds shared function but leaves labels duplicated", changed(REPORTS, "reports.py", "return [classify(row['status']) for row in rows]", "return [row['status'].strip().casefold() if row['status'] and row['status'].strip() else 'unknown' for row in rows]"))])


def put(root: Path, files: dict[str, str]) -> None:
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def export() -> str:
    return "".join(json.dumps({key: case[key] for key in KEYS}, ensure_ascii=True) + "\n" for case in CASES)


if __name__ == "__main__":
    target = Path(__file__).with_name("tasks.coding.jsonl")
    target.write_text(export(), encoding="utf-8", newline="\n")
    print(f"wrote {len(CASES)} coding cases to {target.name}")
