"""Where a real-model run is recorded: Langfuse with both keys, nowhere without."""

import io

import pytest
from amp_eval.dataset_runs import LangfuseDatasetRuns, NoDatasetRuns, dataset_runs_from_env


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-0000"},
        {"LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000"},
        {"LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": ""},
    ],
)
def test_without_both_langfuse_keys_nothing_is_recorded_and_it_says_so(
    env: dict[str, str],
) -> None:
    err = io.StringIO()
    runs = dataset_runs_from_env(env, err)
    assert isinstance(runs, NoDatasetRuns)
    assert "not recorded" in err.getvalue()


def test_with_both_keys_runs_go_to_langfuse() -> None:
    env = {"LANGFUSE_PUBLIC_KEY": "pk-lf-dummy-0000", "LANGFUSE_SECRET_KEY": "sk-lf-dummy-0000"}
    assert isinstance(dataset_runs_from_env(env, io.StringIO()), LangfuseDatasetRuns)
