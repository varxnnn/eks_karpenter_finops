import json
import logging
import signal
import threading
import unittest
from io import StringIO

from watchdog import (
    FallbackWatchdog,
    JsonFormatter,
    WatchdogConfig,
    count_ready_karpenter_nodes,
    install_signal_handlers,
    run_loop,
)


def make_nodes(ready_count: int) -> dict:
    items = []
    for _ in range(ready_count):
        items.append({"status": {"conditions": [{"type": "Ready", "status": "True"}]}})
    return {"items": items}


class TestFallbackWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 100.0
        self.desired = 0
        self.updates: list[int] = []
        self.alerts: list[tuple[str, str]] = []
        self.node_count = 2
        self.cfg = WatchdogConfig(
            cluster_name="example-eks-prod",
            fallback_nodegroup="example-eks-prod-fallback-compute",
            target_desired_size=3,
            poll_interval_seconds=15,
            zero_node_grace_seconds=45,
        )
        self.wd = FallbackWatchdog(
            config=self.cfg,
            list_nodes_fn=lambda: make_nodes(self.node_count),
            describe_nodegroup_fn=lambda: {"nodegroup": {"scalingConfig": {"desiredSize": self.desired}}},
            update_nodegroup_fn=self._update,
            notify_fn=lambda subj, msg: self.alerts.append((subj, msg)),
            clock_fn=lambda: self.now,
        )

    def _update(self, target: int) -> None:
        self.desired = target
        self.updates.append(target)

    def test_count_ready_ignores_not_ready(self) -> None:
        payload = {
            "items": [
                {"status": {"conditions": [{"type": "Ready", "status": "True"}]}},
                {"status": {"conditions": [{"type": "Ready", "status": "False"}]}},
            ]
        }
        self.assertEqual(count_ready_karpenter_nodes(payload), 1)

    def test_healthy_never_scales(self) -> None:
        self.assertEqual(self.wd.step(), "healthy")
        self.now += 60
        self.assertEqual(self.wd.step(), "healthy")
        self.assertEqual(self.updates, [])

    def test_timer_resets_if_karpenter_recovers_before_45s(self) -> None:
        self.node_count = 0
        self.assertEqual(self.wd.step(), "waiting")
        self.now += 30
        self.assertEqual(self.wd.step(), "waiting")
        self.node_count = 1
        self.now += 10
        self.assertEqual(self.wd.step(), "healthy")

        # Subsequent zero-node window must wait a full 45s again.
        self.node_count = 0
        self.now += 5
        self.assertEqual(self.wd.step(), "waiting")
        self.now += 40
        self.assertEqual(self.wd.step(), "waiting")
        self.assertEqual(self.updates, [])

    def test_45s_zero_nodes_scales_once_idempotently(self) -> None:
        self.node_count = 0
        self.assertEqual(self.wd.step(), "waiting")
        self.now += 15
        self.assertEqual(self.wd.step(), "waiting")
        self.now += 30
        self.assertEqual(self.wd.step(), "scaled_up")
        self.assertEqual(self.updates, [3])
        self.assertEqual(len(self.alerts), 1)

        # Already >= target_desired_size: no redundant API call or duplicate alert.
        self.now += 15
        self.assertEqual(self.wd.step(), "already_scaled")
        self.assertEqual(self.updates, [3])
        self.assertEqual(len(self.alerts), 1)

    def test_pre_scaled_fallback_nodegroup_is_idempotent(self) -> None:
        self.desired = 4
        self.node_count = 0
        self.assertEqual(self.wd.step(), "waiting")
        self.now += 45
        self.assertEqual(self.wd.step(), "already_scaled")
        self.assertEqual(self.updates, [])
        self.assertEqual(self.alerts, [])

    def test_transient_k8s_api_errors_do_not_crash_or_trigger_failover(self) -> None:
        attempts = 0
        stop_event = threading.Event()

        def flaky_list_nodes() -> dict:
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise TimeoutError('k8s api error:\n"connection reset"')
            stop_event.set()
            return make_nodes(2)

        wd = FallbackWatchdog(
            config=self.cfg,
            list_nodes_fn=flaky_list_nodes,
            describe_nodegroup_fn=lambda: {"nodegroup": {"scalingConfig": {"desiredSize": 0}}},
            update_nodegroup_fn=self._update,
            notify_fn=lambda subj, msg: self.alerts.append((subj, msg)),
            clock_fn=lambda: self.now,
        )

        run_loop(wd, poll_interval_seconds=0.005, stop_event=stop_event)
        self.assertEqual(attempts, 3)
        self.assertEqual(self.updates, [])
        self.assertEqual(self.alerts, [])

    def test_graceful_shutdown_stops_loop_on_sigterm(self) -> None:
        stop_event = threading.Event()
        previous_sigterm = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
        previous_sigint = signal.getsignal(signal.SIGINT)
        try:
            install_signal_handlers(stop_event)
            sig = signal.SIGTERM if hasattr(signal, "SIGTERM") else signal.SIGINT
            handler = signal.getsignal(sig)
            self.assertTrue(callable(handler))

            done = threading.Event()

            def runner() -> None:
                run_loop(self.wd, poll_interval_seconds=30.0, stop_event=stop_event)
                done.set()

            thread = threading.Thread(target=runner, daemon=True)
            thread.start()
            # Trigger signal handler directly to verify immediate wakeup without waiting 30s.
            handler(int(sig), None)
            self.assertTrue(done.wait(timeout=1.0))
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)

    def test_json_formatter_escapes_quotes_and_newlines(self) -> None:
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())
        test_logger = logging.getLogger("test_json_escape")
        test_logger.handlers.clear()
        test_logger.addHandler(handler)
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False

        test_logger.error({"event": "watchdog_poll_error", "error": 'bad "quote"\nnewline'})
        test_logger.info('plain message with "quotes"\nand newline')

        lines = stream.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(first["event"], "watchdog_poll_error")
        self.assertIn("newline", first["error"])
        self.assertIn('"quotes"', second["msg"])


if __name__ == "__main__":
    unittest.main()
