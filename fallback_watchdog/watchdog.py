"""Automated 45-second fallback node group watchdog for Amazon EKS + Karpenter.

Polls the Kubernetes API every 15 seconds for Ready nodes carrying the
karpenter.sh/nodepool label. If zero Ready Karpenter nodes exist continuously
for 45 seconds (or the configured threshold), the watchdog scales up the
standby AWS managed node group idempotently and publishes an SNS alert.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass


class JsonFormatter(logging.Formatter):
    """Formats every log record as valid single-line JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
        }
        if isinstance(record.msg, dict):
            payload.update(record.msg)
        else:
            msg = record.getMessage()
            try:
                parsed = json.loads(msg)
                if isinstance(parsed, dict):
                    payload.update(parsed)
                else:
                    payload["msg"] = msg
            except (TypeError, ValueError):
                payload["msg"] = msg

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=True)


def configure_logging() -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("fallback_watchdog")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    root.propagate = False
    return root


log = configure_logging()


@dataclass
class WatchdogConfig:
    cluster_name: str
    fallback_nodegroup: str
    target_desired_size: int = 3
    poll_interval_seconds: int = 15
    zero_node_grace_seconds: int = 45
    sns_topic_arn: str = ""
    label_selector: str = "karpenter.sh/nodepool"


def count_ready_karpenter_nodes(nodes_payload: dict) -> int:
    ready = 0
    for item in nodes_payload.get("items", []):
        conditions = item.get("status", {}).get("conditions", [])
        if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
            ready += 1
    return ready


def fetch_k8s_nodes(label_selector: str) -> dict:
    token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    ca_path = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    with open(token_path, "r", encoding="utf-8") as fh:
        token = fh.read().strip()

    query = urllib.parse.urlencode({"labelSelector": label_selector})
    url = f"https://kubernetes.default.svc/api/v1/nodes?{query}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context(cafile=ca_path)
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class FallbackWatchdog:
    def __init__(
        self,
        config: WatchdogConfig,
        list_nodes_fn: Callable[[], dict],
        describe_nodegroup_fn: Callable[[], dict],
        update_nodegroup_fn: Callable[[int], None],
        notify_fn: Callable[[str, str], None],
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.list_nodes_fn = list_nodes_fn
        self.describe_nodegroup_fn = describe_nodegroup_fn
        self.update_nodegroup_fn = update_nodegroup_fn
        self.notify_fn = notify_fn
        self.clock_fn = clock_fn
        self.zero_since: float | None = None

    def step(self) -> str:
        now = self.clock_fn()
        ready_count = count_ready_karpenter_nodes(self.list_nodes_fn())

        if ready_count > 0:
            if self.zero_since is not None:
                log.info({"event": "karpenter_recovered", "ready_nodes": ready_count})
            self.zero_since = None
            return "healthy"

        if self.zero_since is None:
            self.zero_since = now
            log.warning({"event": "zero_karpenter_nodes_detected", "grace_s": self.config.zero_node_grace_seconds})
            return "waiting"

        elapsed = now - self.zero_since
        if elapsed < self.config.zero_node_grace_seconds:
            log.warning({"event": "zero_karpenter_nodes_persisting", "elapsed_s": round(elapsed, 2)})
            return "waiting"

        ng = self.describe_nodegroup_fn()
        scaling = ng.get("nodegroup", {}).get("scalingConfig", {})
        current_desired = int(scaling.get("desiredSize", 0))
        if current_desired >= self.config.target_desired_size:
            log.info({"event": "fallback_already_scaled", "desired_size": current_desired})
            return "already_scaled"

        self.update_nodegroup_fn(self.config.target_desired_size)
        msg = (
            f"Zero Ready Karpenter nodes on {self.config.cluster_name} for {int(elapsed)}s. "
            f"Scaled fallback node group {self.config.fallback_nodegroup} "
            f"from {current_desired} to {self.config.target_desired_size}."
        )
        self.notify_fn("EKS Karpenter Fallback Triggered", msg)
        log.error({"event": "fallback_scaled_up", "target": self.config.target_desired_size})
        return "scaled_up"


def run_loop(
    watchdog: FallbackWatchdog,
    poll_interval_seconds: float,
    stop_event: threading.Event,
) -> None:
    """Poll the watchdog until stop_event is set, catching transient API errors."""
    while not stop_event.is_set():
        try:
            watchdog.step()
        except Exception as exc:  # noqa: BLE001
            log.error({"event": "watchdog_poll_error", "error": str(exc)})
        stop_event.wait(timeout=poll_interval_seconds)


def install_signal_handlers(stop_event: threading.Event) -> None:
    def _handle_signal(signum: int, _frame: object) -> None:
        log.info({"event": "watchdog_shutdown_signal", "signal": signum})
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)


def main() -> int:
    import boto3

    cfg = WatchdogConfig(
        cluster_name=os.environ["CLUSTER_NAME"],
        fallback_nodegroup=os.environ["FALLBACK_NODEGROUP"],
        target_desired_size=int(os.environ.get("TARGET_DESIRED_SIZE", "3")),
        poll_interval_seconds=int(os.environ.get("POLL_INTERVAL_SECONDS", "15")),
        zero_node_grace_seconds=int(os.environ.get("ZERO_NODE_GRACE_SECONDS", "45")),
        sns_topic_arn=os.environ.get("SNS_TOPIC_ARN", ""),
    )

    eks = boto3.client("eks")
    sns = boto3.client("sns")

    def notify(subject: str, message: str) -> None:
        if cfg.sns_topic_arn:
            sns.publish(TopicArn=cfg.sns_topic_arn, Subject=subject, Message=message)

    watchdog = FallbackWatchdog(
        config=cfg,
        list_nodes_fn=lambda: fetch_k8s_nodes(cfg.label_selector),
        describe_nodegroup_fn=lambda: eks.describe_nodegroup(
            clusterName=cfg.cluster_name,
            nodegroupName=cfg.fallback_nodegroup,
        ),
        update_nodegroup_fn=lambda desired: eks.update_nodegroup_config(
            clusterName=cfg.cluster_name,
            nodegroupName=cfg.fallback_nodegroup,
            scalingConfig={"desiredSize": desired},
        ),
        notify_fn=notify,
    )

    stop_event = threading.Event()
    install_signal_handlers(stop_event)
    log.info({"event": "watchdog_started", "cluster": cfg.cluster_name, "grace_s": cfg.zero_node_grace_seconds})
    run_loop(watchdog, cfg.poll_interval_seconds, stop_event)
    log.info({"event": "watchdog_stopped"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
