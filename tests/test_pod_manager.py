from __future__ import annotations

import http.client
import importlib.util
import os
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import mock_runpod  # noqa: E402

spec = importlib.util.spec_from_file_location("pod_manager_lifecycle_test", ROOT / "harness/pod_manager.py")
pm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pm)


class PodLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(pm, POD_ID="fixture", IDLE_SECONDS=10, START_TIMEOUT=2,
                                        POLL_SECONDS=1, STOP_SETTLE_SECONDS=300, _last_used=0,
                                        _stop_requested=False, _stop_requested_at=0.0,
                                        _start_unconfirmed=False))
        self.clock = self.enterContext(patch.object(pm.time, "time", return_value=100))
        self.sleep = self.enterContext(patch.object(pm.time, "sleep"))
        self.health = self.enterContext(patch.object(pm, "healthy", return_value=False))
        self.action = self.enterContext(patch.object(pm, "_action", return_value=(202, "{}")))
        self.enterContext(patch.object(pm.urllib.request, "urlopen",
                                       side_effect=AssertionError("No live network allowed")))

    def test_unmanaged_pod_does_not_start_or_stop(self):
        pm.POD_ID = ""
        pm.ensure_ready()
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.health.assert_not_called()
        self.action.assert_not_called()

    def test_healthy_pod_is_reused(self):
        self.health.return_value = True
        pm.ensure_ready()
        self.action.assert_not_called()
        self.assertEqual(pm._last_used, 100)

    def test_accepted_start_waits_for_health(self):
        self.health.side_effect = [False, False, True]
        notify = Mock()
        pm.ensure_ready(notify)
        self.action.assert_called_once_with("start")
        self.sleep.assert_called_once_with(1)
        self.assertEqual(notify.call_args.args, ("Model server is ready.",))

    def test_rejected_start_fails_without_polling_or_response_body(self):
        self.sleep.side_effect = AssertionError("Rejected starts must not poll")
        for status in (401, 409, 429, 503):
            with self.subTest(status=status):
                self.action.return_value = (status, "private response body")
                self.health.reset_mock()
                self.sleep.reset_mock()
                with self.assertRaises(RuntimeError) as failure:
                    pm.ensure_ready()
                self.assertIn(str(status), str(failure.exception))
                self.assertNotIn("private response body", str(failure.exception))
                self.health.assert_called_once_with()
                self.sleep.assert_not_called()

    def test_start_transport_failure_propagates_without_polling(self):
        self.action.side_effect = urllib.error.URLError("fixture outage")
        with self.assertRaises(urllib.error.URLError):
            pm.ensure_ready()
        self.health.assert_called_once_with()
        self.sleep.assert_not_called()

    def test_accepted_start_timeout_leaves_pod_eligible_for_idle_stop(self):
        self.clock.side_effect = [0, 0, 1, 3]
        with self.assertRaisesRegex(TimeoutError, "GPU pod not healthy"):
            pm.ensure_ready()
        self.clock.side_effect = None
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual(self.action.call_args.args, ("stop",))

    def test_idle_unhealthy_pod_is_stopped_without_health_probe(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.action.assert_called_once_with("stop")
        self.health.assert_not_called()

    def test_active_or_recently_used_pod_is_not_stopped(self):
        self.assertFalse(pm.stop_if_idle(lambda: 1))
        pm.touch()
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.action.assert_not_called()

    def test_activity_is_rechecked_under_lock(self):
        active = Mock(side_effect=[0, 1])
        self.assertFalse(pm.stop_if_idle(active))
        self.action.assert_not_called()

    def test_recent_touch_is_rechecked_under_lock(self):
        with patch.object(pm, "_lock") as lock:
            lock.__enter__.side_effect = pm.touch
            self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.action.assert_not_called()

    def test_successful_stop_is_not_repeated_until_next_start(self):
        self.health.return_value = True
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        pm.ensure_ready()
        pm._last_used = 0
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual([call.args for call in self.action.call_args_list],
                         [("stop",), ("start",), ("stop",)])

    def test_shutdown_request_is_not_mistaken_for_a_warm_pod(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.health.return_value = True
        pm.ensure_ready()
        self.assertEqual(self.action.call_args.args, ("start",))
        self.assertFalse(pm._stop_requested)

    def test_failed_restart_preserves_shutdown_state_for_next_request(self):
        for failure in ((503, "private response body"), urllib.error.URLError("fixture outage")):
            with self.subTest(failure=type(failure).__name__):
                pm._last_used = 0
                pm._stop_requested = False
                self.action.reset_mock()
                self.action.side_effect = [(202, "{}"), failure, (202, "{}")]
                self.health.return_value = True
                self.assertTrue(pm.stop_if_idle(lambda: 0))
                with self.assertRaises((RuntimeError, urllib.error.URLError)):
                    pm.ensure_ready()
                self.assertTrue(pm._stop_requested)
                pm.ensure_ready()
                self.assertFalse(pm._stop_requested)
                self.assertEqual([call.args for call in self.action.call_args_list],
                                 [("stop",), ("start",), ("start",)])

    def test_unconfirmed_restart_does_not_disable_idle_stop(self):
        # The idle stop is accepted; the next start's reply is lost after Runpod started the pod.
        self.action.side_effect = [(202, "{}"), urllib.error.URLError("reply lost"), (202, "{}")]
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        with self.assertRaises(urllib.error.URLError):
            pm.ensure_ready()
        self.assertTrue(pm._stop_requested)
        self.health.return_value = True                # the pod is up after all
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + pm.IDLE_SECONDS
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual([call.args for call in self.action.call_args_list],
                         [("stop",), ("start",), ("stop",)])

    def test_unconfirmed_restart_of_a_pod_that_never_answers_is_still_stopped(self):
        for failure in (urllib.error.URLError("reply lost"), (502, "gateway error")):
            with self.subTest(failure=type(failure).__name__):
                pm._last_used, pm._stop_requested, pm._start_unconfirmed = 0, False, False
                self.clock.return_value = 100
                self.action.reset_mock()
                self.action.side_effect = [(202, "{}"), failure, (202, "{}")]
                self.health.return_value = False           # the restarted model never comes up
                self.assertTrue(pm.stop_if_idle(lambda: 0))
                with self.assertRaises((RuntimeError, urllib.error.URLError)):
                    pm.ensure_ready()
                self.health.reset_mock()
                self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + pm.IDLE_SECONDS
                self.assertTrue(pm.stop_if_idle(lambda: 0))
                self.health.assert_not_called()            # an unknown start is not judged by /health
                self.assertEqual([call.args for call in self.action.call_args_list],
                                 [("stop",), ("start",), ("stop",)])
                self.assertFalse(pm._start_unconfirmed)

    def test_rejected_start_does_not_force_a_stop(self):
        self.action.side_effect = [(202, "{}"), (401, "unauthorized")]
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        with self.assertRaises(RuntimeError):
            pm.ensure_ready()
        self.assertFalse(pm._start_unconfirmed)           # Runpod refused: the pod stayed down
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + pm.IDLE_SECONDS
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.health.assert_called_once_with()
        self.assertEqual(self.action.call_count, 2)

    def test_activity_during_the_health_probe_prevents_the_stop(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + pm.IDLE_SECONDS
        pm._last_used = 0

        def probe():
            pm.touch()                                     # a request arrives while /health is asked
            return True
        self.health.side_effect = probe
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.action.assert_called_once_with("stop")

    def test_stop_is_not_repeated_while_the_pod_is_settling_or_down(self):
        self.health.return_value = True                # a stopping pod may still answer
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS - 1
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.health.assert_not_called()
        self.health.return_value = False               # settled and down, as requested
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + 1
        self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.health.assert_called_once_with()
        self.action.assert_called_once_with("stop")

    def test_pod_that_answers_after_the_settle_window_is_stopped_again(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.health.return_value = True                # back up, with no start sent from here
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + 1
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.health.assert_called_once_with()
        self.assertFalse(pm._start_unconfirmed)
        self.assertEqual([call.args for call in self.action.call_args_list], [("stop",), ("stop",)])

    def test_request_long_after_an_idle_stop_starts_the_pod_again(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + 1
        self.health.side_effect = [False, True]        # down as requested, then up after the start
        pm.ensure_ready()
        self.assertEqual([call.args for call in self.action.call_args_list], [("stop",), ("start",)])
        self.assertFalse(pm._stop_requested or pm._start_unconfirmed)

    def test_unconfirmed_restart_inside_the_settle_window_is_stopped_once_idle(self):
        self.action.side_effect = [(202, "{}"), urllib.error.URLError("reply lost"), (202, "{}")]
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.clock.return_value = 110
        with self.assertRaises(urllib.error.URLError):
            pm.ensure_ready()
        self.clock.return_value = 110 + pm.IDLE_SECONDS + 1  # idle again, well inside the window
        self.assertTrue(pm._settling())
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.health.assert_not_called()
        self.assertEqual([call.args for call in self.action.call_args_list],
                         [("stop",), ("start",), ("stop",)])

    def test_the_health_probe_runs_outside_the_lock(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + pm.IDLE_SECONDS
        probing, release = threading.Event(), threading.Event()

        def slow_probe():
            probing.set()
            release.wait(5)
            return False
        self.health.side_effect = slow_probe
        watchdog = threading.Thread(target=pm.stop_if_idle, args=(lambda: 0,))
        watchdog.start()
        try:
            self.assertTrue(probing.wait(5))
            free = pm._lock.acquire(blocking=False)    # what a request needs to start the pod
            if free:
                pm._lock.release()
            self.assertTrue(free, "the /health probe holds the lock that requests need")
        finally:
            release.set()
            watchdog.join(5)

    def test_pod_running_long_after_a_stop_is_reused_without_a_start(self):
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.health.return_value = True                # started from the console, say
        self.clock.return_value = 100 + pm.STOP_SETTLE_SECONDS + 1
        pm.ensure_ready()
        self.assertFalse(pm._stop_requested)
        self.action.assert_called_once_with("stop")

    def test_failed_stop_can_be_retried(self):
        self.action.side_effect = [(503, "private response body"), (200, "{}")]
        with self.assertLogs(pm.__name__, "WARNING") as logs:
            self.assertFalse(pm.stop_if_idle(lambda: 0))
        self.assertIn("503", logs.output[0])
        self.assertNotIn("private response body", logs.output[0])
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual(self.action.call_count, 2)

    def test_stop_transport_failure_remains_retryable(self):
        self.action.side_effect = [urllib.error.URLError("fixture outage"), (202, "{}")]
        with self.assertRaises(urllib.error.URLError):
            pm.stop_if_idle(lambda: 0)
        self.assertFalse(pm._stop_requested)
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual(self.action.call_count, 2)

    def test_watchdog_survives_transport_failures(self):
        for error in (urllib.error.URLError("private fixture URL"), OSError("private fixture path"),
                      http.client.IncompleteRead(b"private fixture body"),
                      RuntimeError("private fixture: dictionary changed size during iteration")):
            with self.subTest(error=type(error).__name__):
                self.sleep.side_effect = [None, None, SystemExit]
                with patch.object(pm, "stop_if_idle", side_effect=[error, False]) as stop:
                    with patch.object(threading, "excepthook"), self.assertLogs(pm.__name__, "WARNING") as logs:
                        thread = pm.start_watchdog(lambda: 0, every=3)
                        thread.join(1)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(stop.call_count, 2)
                    self.assertEqual(len(logs.output), 1)
                    self.assertNotIn("private fixture", logs.output[0])
                self.sleep.reset_mock()

    def test_concurrent_requests_share_one_start(self):
        ready = False
        barrier, failures = threading.Barrier(3), []
        second_caller, calls, count = threading.Event(), [], threading.Lock()

        def health():
            seen = ready                               # what this caller would act on
            with count:
                calls.append(seen)
                first = len(calls) == 1
            if first:
                second_caller.wait(0.5)                # without the lock a second caller gets here now
            else:
                second_caller.set()
            return seen

        self.health.side_effect = health

        def start(action):
            nonlocal ready
            ready = True
            return 202, "{}"

        def request():
            try:
                barrier.wait(timeout=1)
                pm.ensure_ready()
            except Exception as error:
                failures.append(error)

        self.action.side_effect = start
        threads = [threading.Thread(target=request) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        for thread in threads:
            thread.join(1)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(failures, [])
        self.action.assert_called_once_with("start")


class RunpodApiTests(unittest.TestCase):
    """The pod manager against tests/mock_runpod.py, which follows Runpod's REST API v2."""

    @classmethod
    def setUpClass(cls):
        cls.server, port = mock_runpod.start()
        cls.base = f"http://127.0.0.1:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        with mock_runpod.LOCK:
            mock_runpod.STATE.update(running=False, polls_left=0, starts=0, stops=0, bad_auth=0,
                                     warm_polls=2, conflicts=0, bad_requests=0, limited=False,
                                     read_reply=None, calls=[])
        self.state = mock_runpod.STATE
        self.enterContext(patch.multiple(
            pm, API=f"{self.base}/v2", POD_ID="pod123", RUNPOD_KEY="rp-key",
            HEALTH_URL=f"{self.base}/health", START_TIMEOUT=10, POLL_SECONDS=0.01,
            IDLE_SECONDS=10, STOP_SETTLE_SECONDS=300, _last_used=0, _stop_requested=False,
            _stop_requested_at=0.0, _start_unconfirmed=False))

    def test_default_endpoint_is_rest_api_v2(self):
        with patch.dict(os.environ):
            os.environ.pop("RUNPOD_API", None)
            fresh_spec = importlib.util.spec_from_file_location("pod_manager_default_api",
                                                                ROOT / "harness/pod_manager.py")
            fresh = importlib.util.module_from_spec(fresh_spec)
            fresh_spec.loader.exec_module(fresh)
        self.assertEqual(fresh.API, "https://api.runpod.io/v2")

    def test_start_and_stop_go_to_the_v2_action_endpoint(self):
        pm.ensure_ready()
        pm._last_used = 0
        self.assertTrue(pm.stop_if_idle(lambda: 0))
        self.assertEqual(self.state["calls"],
                         [("POST", "/v2/pods/pod123/action", {"action": "start"}),
                          ("POST", "/v2/pods/pod123/action", {"action": "stop"})])
        self.assertEqual((self.state["starts"], self.state["stops"], self.state["bad_auth"],
                          self.state["bad_requests"]), (1, 1, 0, 0))
        self.assertFalse(self.state["running"])

    def test_start_refused_because_the_pod_is_already_up_waits_for_its_model(self):
        # Started from the console, say, or by a start whose reply was lost: the model loads,
        # and the start counts as accepted, which clears what our idle stop or the lost
        # reply left behind.
        settled = pm.STOP_SETTLE_SECONDS + 1
        # case: (status the read finds, _stop_requested, _start_unconfirmed, seconds since our stop)
        cases = {"started elsewhere": ("RUNNING", False, False, 0),
                 "started elsewhere, still starting": ("STARTING", False, False, 0),
                 "started elsewhere, still provisioning": ("PROVISIONING", False, False, 0),
                 "started elsewhere after our stop": ("RUNNING", True, False, settled),
                 "a lost start reply": ("RUNNING", False, True, 0),
                 "a lost restart reply": ("STARTING", True, True, settled),
                 "a lost restart reply while the stop settles": ("PROVISIONING", True, True, 10)}
        for case, (status, stop_requested, unconfirmed, since_stop) in cases.items():
            with self.subTest(case=case, status=status):
                pm._stop_requested, pm._start_unconfirmed = stop_requested, unconfirmed
                pm._stop_requested_at = time.time() - since_stop
                read = None if status == "RUNNING" else (200, f'{{"status": "{status}"}}'.encode())
                self.state.update(running=True, polls_left=2, read_reply=read, conflicts=0)
                notes = []
                pm.ensure_ready(notes.append)
                self.assertEqual(notes[-1], "Model server is ready.")
                self.assertEqual((self.state["conflicts"], self.state["starts"]), (1, 0))
                self.assertFalse(pm._stop_requested or pm._start_unconfirmed)

    def test_start_refused_for_a_pod_already_up_whose_model_never_answers_says_so(self):
        # Runpod refused the start (409) because the pod is up, and its model server never
        # answers /health. The timeout must say that, not that Runpod accepted a start.
        pm.START_TIMEOUT = 0.3
        for status, read in (("RUNNING", None), ("STARTING", (200, b'{"status": "STARTING"}'))):
            with self.subTest(status=status):
                self.state.update(running=True, polls_left=10 ** 6, read_reply=read, conflicts=0)
                with self.assertRaises(TimeoutError) as failure:
                    pm.ensure_ready()
                message = str(failure.exception)
                self.assertIn(f"Runpod reported the pod already {status} (HTTP 409)", message)
                self.assertIn("Check the pod log and LLM_HEALTH_URL", message)
                self.assertNotIn("accepted", message)
                self.assertEqual((self.state["conflicts"], self.state["starts"]), (1, 0))

    def test_start_refused_for_the_account_limits_still_fails(self):
        self.state["limited"] = True
        with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
            pm.ensure_ready()
        self.assertFalse(pm._start_unconfirmed)        # Runpod refused: the pod stayed down
        self.assertEqual((self.state["conflicts"], self.state["starts"]), (1, 0))

    def test_idle_stop_of_a_pod_that_is_already_down_is_sent_once(self):
        # The chat server started while the pod was stopped, or a start with an unknown
        # outcome left it down. Runpod refuses the stop, and that is where the stop leads.
        for unconfirmed in (False, True):
            with self.subTest(unconfirmed=unconfirmed):
                self.state.update(calls=[], conflicts=0)
                pm._stop_requested, pm._start_unconfirmed = False, unconfirmed
                with self.assertNoLogs(pm.__name__, "WARNING"):
                    self.assertTrue(pm.stop_if_idle(lambda: 0))
                    self.assertFalse(pm.stop_if_idle(lambda: 0))      # settling
                    pm._stop_requested_at -= pm.STOP_SETTLE_SECONDS + 1
                    self.assertFalse(pm.stop_if_idle(lambda: 0))      # /health says it is down
                self.assertEqual(self.state["calls"],
                                 [("POST", "/v2/pods/pod123/action", {"action": "stop"}),
                                  ("GET", "/v2/pods/pod123", None)])
                self.assertEqual((self.state["conflicts"], self.state["stops"]), (1, 0))
                self.assertFalse(pm._start_unconfirmed)

    def test_a_conflict_is_not_taken_as_success_when_the_status_cannot_be_read(self):
        for reply in ((500, b'{"title": "Internal Server Error", "status": 500}'),
                      (403, b'{"title": "Forbidden", "status": 403}'),    # a key without pods:read
                      (502, b'{"status": "EXITED"}'),                     # an error reply is not read
                      (200, b"not json"), (200, b'["EXITED"]'), (200, b'{"status": null}'),
                      (200, b'{"status": ["EXITED"]}')):
            with self.subTest(reply=reply):
                self.state.update(read_reply=reply, running=False, conflicts=0)
                pm._stop_requested = False
                with self.assertLogs(pm.__name__, "WARNING") as logs:
                    self.assertFalse(pm.stop_if_idle(lambda: 0))
                self.assertIn("409", logs.output[0])
                self.state.update(running=True, polls_left=10 ** 6)  # up, its model still loading
                with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
                    pm.ensure_ready()
                self.assertEqual(self.state["conflicts"], 2)
                pm._last_used = 0

    def test_a_conflict_is_not_taken_as_success_when_the_status_read_fails_in_transport(self):
        # The read after the 409 fails in transport: the mock closes the connection without a
        # reply or cuts the reply short, or the read cannot connect in time (URLError), or it
        # connects and then gets no reply in time (TimeoutError) or is reset
        # (ConnectionResetError). urllib wraps only connect and send errors in URLError.
        # Where the pod is stays unknown.
        call = pm._call

        def get_raises(error):
            """_call, except that the GET raises error() in place of a reply."""
            def client(method, path, body=None):
                if method == "GET":
                    raise error()
                return call(method, path, body)
            return client

        clients = {
            "_call": call,
            "unreachable": get_raises(lambda: urllib.error.URLError(TimeoutError("timed out"))),
            "no reply in time": get_raises(lambda: TimeoutError("timed out")),
            "reset": get_raises(lambda: ConnectionResetError("Connection reset by peer"))}
        for read_reply, client in (("drop", "_call"), ("cut", "_call"), (None, "unreachable"),
                                   (None, "no reply in time"), (None, "reset")):
            with self.subTest(read_reply=read_reply, client=client), \
                    patch.object(pm, "_call", clients[client]):
                self.state.update(read_reply=read_reply, running=False, conflicts=0)
                pm._stop_requested, pm._last_used = False, 0
                with self.assertLogs(pm.__name__, "WARNING") as logs:
                    self.assertFalse(pm.stop_if_idle(lambda: 0))
                self.assertIn("409", logs.output[0])
                self.state.update(running=True, polls_left=10 ** 6)  # up, its model still loading
                with self.assertRaisesRegex(RuntimeError, "HTTP 409"):
                    pm.ensure_ready()
                self.assertFalse(pm._start_unconfirmed)        # Runpod refused: it started nothing
                self.assertEqual(self.state["conflicts"], 2)

    def test_the_mock_takes_the_action_bodies_v2_documents(self):
        # PodActionRequest holds "action" and, for a start only, an optional "stopAt" date-time.
        # It allows no other field. The mock answers 422 to every body it refuses.
        stop_at = "2030-01-01T00:00:00Z"
        for body, code in (({"action": "start", "stopAt": stop_at}, 200),
                           ({"action": "start", "stopAt": 1893456000}, 422),
                           ({"action": "stop", "stopAt": stop_at}, 422),
                           ({"action": "start", "force": True}, 422)):
            with self.subTest(body=body):
                self.state["running"] = False
                self.assertEqual(pm._call("POST", "/action", body)[0], code)


if __name__ == "__main__":
    unittest.main()
