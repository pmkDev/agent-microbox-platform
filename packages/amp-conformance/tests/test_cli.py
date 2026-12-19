"""``python -m amp_conformance`` runs the core cases against a chain that is already listening."""

import pytest
from amp_conformance import mock_upstream
from amp_conformance.__main__ import main


def test_the_cli_passes_a_conforming_chain(capsys: pytest.CaptureFixture[str]) -> None:
    with mock_upstream() as url:
        status = main(["--entry", url, "--upstream", url])

    assert status == 0
    out = capsys.readouterr().out
    assert "PASS plain-text" in out
    assert "FAIL" not in out


def test_the_cli_fails_a_chain_that_answers_differently(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An entry without the script gives the default reply where the upstream says hello.
    with mock_upstream() as upstream, mock_upstream(fixtures=[]) as entry:
        status = main(["--entry", entry, "--upstream", upstream, "--case", "plain-text"])

    assert status == 1
    assert "FAIL plain-text" in capsys.readouterr().out
