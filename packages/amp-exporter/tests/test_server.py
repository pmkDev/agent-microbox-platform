"""The exporter as a service: a stored run directory in, ``/metrics`` over HTTP out."""

import urllib.request
from pathlib import Path

from amp_exporter.server import start
from prometheus_client.parser import text_string_to_metric_families

FIXTURES = Path(__file__).parent / "fixtures" / "microbox-events-v1"


def test_metrics_are_served_over_http_and_refreshed_from_the_store(tmp_path: Path) -> None:
    exporter = start(tmp_path, host="127.0.0.1", port=0)
    try:
        url = f"http://127.0.0.1:{exporter.port}/metrics"

        def runs() -> float:
            with urllib.request.urlopen(url, timeout=5) as response:
                text = response.read().decode()
            return sum(
                sample.value
                for family in text_string_to_metric_families(text)
                for sample in family.samples
                if sample.name == "amp_microbox_runs_total"
            )

        assert runs() == 0
        run = "20261219T193214Z-c2a603e947f80a03"
        for suffix in (".jsonl", ".summary.json"):
            (tmp_path / f"{run}{suffix}").write_bytes((FIXTURES / f"{run}{suffix}").read_bytes())
        exporter.refresh()
        assert runs() == 1
    finally:
        exporter.shutdown()
