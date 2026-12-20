"""`amp alert test`: a synthetic alert through Alertmanager to its Slack receiver.

Alertmanager is faked at its HTTP seam: the alerts API (``/api/v2/alerts``) and the
notification counters on ``/metrics``, which is what the command reads. The fake routes
alerts to a receiver and, once an alert is in, sends one notification that succeeds or
fails, or sends none. The negative cases prove that a route that does not reach Slack,
a webhook that does not take the message and a notification that never goes out each
fail the test.
"""

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx2
import pytest
from amp_cli.main import main

Delivery = Literal["ok", "fail", "none"]


@dataclass
class FakeAlertmanager:
    delivery: Delivery = "ok"
    receiver: str = "slack"
    alerts: list[dict[str, Any]] = field(default_factory=lambda: [])
    sent: int = 0
    failed: int = 0
    # An unrelated receiver's counters, which the command must not count.
    other_sent: int = 7

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path == "/api/v2/alerts":
            self.alerts.extend(json.loads(request.content))
            return httpx2.Response(200)
        if request.method == "GET" and request.url.path == "/api/v2/alerts":
            wanted = request.url.params.get("filter", "")
            listed = [
                {
                    "labels": a["labels"],
                    "annotations": a.get("annotations", {}),
                    "receivers": [{"name": self.receiver}],
                    "status": {"state": "active"},
                }
                for a in self.alerts
                if f'amp_test_id="{a["labels"].get("amp_test_id")}"' == wanted
            ]
            return httpx2.Response(200, json=listed)
        if request.method == "GET" and request.url.path == "/metrics":
            if self.alerts and self.sent == 0 and self.delivery != "none":
                self.sent = 1
                self.failed = 1 if self.delivery == "fail" else 0
            return httpx2.Response(200, text=self.metrics())
        return httpx2.Response(404)

    def metrics(self) -> str:
        return "\n".join(
            [
                "# HELP alertmanager_notification_requests_total The total number of attempted notification requests.",  # noqa: E501
                "# TYPE alertmanager_notification_requests_total counter",
                f'alertmanager_notification_requests_total{{integration="slack",receiver_name="{self.receiver}"}} {self.sent}',  # noqa: E501
                f'alertmanager_notification_requests_total{{integration="webhook",receiver_name="other"}} {self.other_sent}',  # noqa: E501
                f'alertmanager_notification_requests_failed_total{{integration="slack",receiver_name="{self.receiver}"}} {self.failed}',  # noqa: E501
                'alertmanager_notification_requests_failed_total{integration="webhook",receiver_name="other"} 3',  # noqa: E501
                "",
            ]
        )


def amp(fake: FakeAlertmanager, *argv: str) -> tuple[int, dict[str, Any] | None, str]:
    client = httpx2.Client(
        base_url="http://alertmanager", transport=httpx2.MockTransport(fake.handle)
    )
    out, err = io.StringIO(), io.StringIO()
    code = main(["alert", "test", "--timeout", "2", *argv], client=client, out=out, err=err)
    printed = out.getvalue().strip()
    return code, json.loads(printed) if printed else None, err.getvalue()


def test_a_delivered_alert_passes_and_says_where_it_went() -> None:
    fake = FakeAlertmanager()

    code, result, _ = amp(fake, "--test-id", "t-0001")

    assert code == 0
    assert result is not None
    assert result["passed"] is True
    assert result["checks"] == {
        "accepted": True,
        "routed_to_slack": True,
        "notification_sent": True,
        "delivered": True,
    }
    assert result["receivers"] == ["slack"]
    assert result["notification_requests"] == {"sent": 1, "failed": 0}
    assert result["alert"]["labels"] == {
        "alertname": "AmpAlertTest",
        "severity": "info",
        "amp_test_id": "t-0001",
    }


def test_the_alert_is_synthetic_and_ends_by_itself() -> None:
    fake = FakeAlertmanager()

    amp(fake, "--test-id", "t-0002")

    (alert,) = fake.alerts
    assert alert["labels"]["alertname"] == "AmpAlertTest"
    assert "amp alert test" in alert["annotations"]["summary"]
    assert alert["startsAt"] < alert["endsAt"]


def test_a_webhook_that_refuses_the_message_fails_the_test() -> None:
    fake = FakeAlertmanager(delivery="fail")

    code, result, _ = amp(fake, "--test-id", "t-0003")

    assert code == 1
    assert result is not None
    assert result["passed"] is False
    assert result["checks"]["routed_to_slack"] is True
    assert result["checks"]["notification_sent"] is True
    assert result["checks"]["delivered"] is False
    assert result["notification_requests"] == {"sent": 1, "failed": 1}


def test_an_alert_routed_elsewhere_fails_the_test() -> None:
    fake = FakeAlertmanager(receiver="null")

    code, result, _ = amp(fake, "--test-id", "t-0004")

    assert code == 1
    assert result is not None
    assert result["checks"]["routed_to_slack"] is False
    assert result["receivers"] == ["null"]
    assert result["passed"] is False


def test_no_notification_within_the_timeout_fails_the_test() -> None:
    fake = FakeAlertmanager(delivery="none")

    code, result, _ = amp(fake, "--test-id", "t-0005", "--timeout", "1")

    assert code == 1
    assert result is not None
    assert result["checks"]["notification_sent"] is False
    assert result["checks"]["delivered"] is False


def test_the_result_is_also_written_to_the_result_file(tmp_path: Path) -> None:
    result_file = tmp_path / "result.json"

    code, result, _ = amp(
        FakeAlertmanager(), "--test-id", "t-0006", "--result-file", str(result_file)
    )

    assert code == 0
    assert json.loads(result_file.read_text()) == result


def test_each_test_has_its_own_id_by_default() -> None:
    fake = FakeAlertmanager()

    amp(fake)
    amp(fake)

    first, second = (a["labels"]["amp_test_id"] for a in fake.alerts)
    assert first != second


@pytest.mark.parametrize("status", [400, 503])
def test_an_alertmanager_that_refuses_the_alert_fails_without_a_traceback(status: int) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, text="no")

    client = httpx2.Client(base_url="http://alertmanager", transport=httpx2.MockTransport(refuse))
    out, err = io.StringIO(), io.StringIO()

    code = main(["alert", "test", "--timeout", "1"], client=client, out=out, err=err)

    assert code == 1
    assert f"Alertmanager refused ({status})" in err.getvalue()


def test_an_unreachable_alertmanager_is_reported() -> None:
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    client = httpx2.Client(
        base_url="http://alertmanager", transport=httpx2.MockTransport(unreachable)
    )
    out, err = io.StringIO(), io.StringIO()

    code = main(["alert", "test", "--timeout", "1"], client=client, out=out, err=err)

    assert code == 1
    assert "cannot reach Alertmanager" in err.getvalue()
