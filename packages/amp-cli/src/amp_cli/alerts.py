"""``amp alert test``: prove the alert route, Alertmanager to the Slack receiver.

It fires one synthetic alert (``AmpAlertTest``, severity ``info``, a fresh
``amp_test_id``) through Alertmanager's API, then reads back where Alertmanager routed it
and, from Alertmanager's own counters, whether the Slack integration sent a notification
and whether that request succeeded. Four checks:

- ``accepted``: Alertmanager took the alert.
- ``routed_to_slack``: the alert is listed with the ``slack`` receiver.
- ``notification_sent``: the Slack integration made at least one request since the test
  began.
- ``delivered``: at least one of those requests succeeded, so the webhook took a message.

The test passes when all four hold. The counters are Alertmanager's, per integration, so
another alert notified at the same moment would count too; a receiver that records what
it gets (the T2 workflow's webhook stub) ties the message to this alert's id.

The alert ends by itself after :data:`ALERT_MINUTES`. Alertmanager is cluster-internal;
``./setup`` runs this command in a pod next to it, and by hand it goes through a
port-forward (``--alertmanager-url``).
"""

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx2

ALERT_NAME = "AmpAlertTest"
RECEIVER = "slack"
ALERT_MINUTES = 5
_POLL_S = 0.5
#: After a failed request, how long to wait for a retry to succeed before giving up.
_RETRY_GRACE_S = 15.0
_SENT = "alertmanager_notification_requests_total"
_FAILED = "alertmanager_notification_requests_failed_total"


class AlertmanagerError(Exception):
    """Alertmanager refused a request."""


def new_test_id() -> str:
    return f"alert-test-{uuid.uuid4().hex[:12]}"


def _timestamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _labels(line: str) -> tuple[str, dict[str, str], str] | None:
    """``name{a="b",...} value`` as (name, labels, value); None for anything else."""
    if not line or line.startswith("#"):
        return None
    head, _, value = line.rpartition(" ")
    name, brace, rest = head.partition("{")
    labels: dict[str, str] = {}
    if brace:
        for pair in rest.rstrip("}").split(","):
            key, _, raw = pair.partition("=")
            if key:
                labels[key.strip()] = raw.strip().strip('"')
    return name, labels, value


def notification_requests(text: str, integration: str = RECEIVER) -> tuple[int, int]:
    """Sent and failed notification requests of ``integration``, from ``/metrics`` text."""
    sent = failed = 0
    for line in text.splitlines():
        parsed = _labels(line.strip())
        if parsed is None or parsed[1].get("integration") != integration:
            continue
        name, _, value = parsed
        if name == _SENT:
            sent += int(float(value))
        elif name == _FAILED:
            failed += int(float(value))
    return sent, failed


def _check(response: httpx2.Response) -> httpx2.Response:
    if response.status_code >= 400:
        raise AlertmanagerError(
            f"Alertmanager refused ({response.status_code}): {response.text[:200]}"
        )
    return response


def _counters(http: httpx2.Client) -> tuple[int, int]:
    return notification_requests(_check(http.get("/metrics")).text)


def alert_test(
    http: httpx2.Client,
    *,
    test_id: str,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fire the synthetic alert and report the four checks (see the module docstring).

    Raises :class:`AlertmanagerError` and ``httpx2.TransportError``.
    """
    deadline = clock() + timeout
    base_sent, base_failed = _counters(http)
    now = datetime.now(UTC)
    labels = {"alertname": ALERT_NAME, "severity": "info", "amp_test_id": test_id}
    alert = {
        "labels": labels,
        "annotations": {
            "summary": "amp alert test: a synthetic alert that proves the route to Slack",
            "description": f"Fired by `amp alert test` (test id {test_id}); nothing is wrong.",
        },
        "startsAt": _timestamp(now),
        "endsAt": _timestamp(now + timedelta(minutes=ALERT_MINUTES)),
    }
    _check(http.post("/api/v2/alerts", json=[alert]))

    receivers: list[str] = []
    while clock() < deadline:
        listed = _check(http.get("/api/v2/alerts", params={"filter": f'amp_test_id="{test_id}"'}))
        for entry in cast(list[dict[str, Any]], listed.json()):
            receivers = sorted(r["name"] for r in cast(list[dict[str, str]], entry["receivers"]))
        if receivers:
            break
        sleep(_POLL_S)

    sent = failed = 0
    failed_at: float | None = None
    while RECEIVER in receivers and clock() < deadline:
        total_sent, total_failed = _counters(http)
        sent, failed = total_sent - base_sent, total_failed - base_failed
        if sent > failed:
            break
        if failed and failed_at is None:
            failed_at = clock()
        if failed_at is not None and clock() - failed_at >= _RETRY_GRACE_S:
            break
        sleep(_POLL_S)

    checks = {
        "accepted": True,
        "routed_to_slack": RECEIVER in receivers,
        "notification_sent": sent > 0,
        "delivered": sent > failed,
    }
    return {
        "scenario": "alert-test",
        "alert": {"labels": labels, "startsAt": alert["startsAt"], "endsAt": alert["endsAt"]},
        "receivers": receivers,
        "notification_requests": {"sent": sent, "failed": failed},
        "checks": checks,
        "passed": all(checks.values()),
    }
