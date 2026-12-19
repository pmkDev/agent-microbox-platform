"""Recording a real-model eval run as a Langfuse dataset run, when Langfuse keys are set.

With ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY`` (keys of the Langfuse Cloud
project ``amp-evals``; ``LANGFUSE_BASE_URL`` optional, Langfuse Cloud EU by default), a
complete run becomes a run of the dataset ``amp-rag-real``: the dataset's items are the
eval's questions (upserted by id), and each item's run carries the agent's outcome (ids
and flags, no answer text) and the scores. Without the keys nothing is recorded, and that
is not an error.

The run is recorded through the Langfuse SDK's experiment API, with a task that returns
the outcome the eval already measured: no model is called here.
"""

from collections.abc import Mapping
from typing import Any, TextIO, cast

from langfuse import Evaluation, Langfuse
from langfuse.api import NotFoundError

from amp_eval.real import DatasetRun

DATASET = "amp-rag-real"
DEFAULT_BASE_URL = "https://cloud.langfuse.com"


class NoDatasetRuns:
    """Records nothing: no Langfuse keys."""

    def record(self, run: DatasetRun) -> None:
        return None


class LangfuseDatasetRuns:
    """Records runs in Langfuse as runs of the dataset :data:`DATASET`."""

    def __init__(self, client: Langfuse, dataset: str = DATASET) -> None:
        self._client = client
        self._dataset = dataset

    def record(self, run: DatasetRun) -> None:
        client = self._client
        try:
            client.get_dataset(self._dataset)
        except NotFoundError:
            client.create_dataset(
                name=self._dataset,
                description="AMP's real-model RAG eval (amp eval rag --real)",
            )
        outcomes: dict[str, dict[str, Any]] = {}
        for item in run.items:
            item_id = f"{self._dataset}-{item.id}"
            client.create_dataset_item(
                dataset_name=self._dataset,
                id=item_id,
                input=item.input,
                expected_output=item.expected_output,
                metadata={"question_id": item.id},
            )
            outcomes[item_id] = {**item.output, "scores": item.scores}

        def task(*, item: Any, **_: Any) -> dict[str, Any]:
            return outcomes[str(item.id)]

        def scores(*, output: Any, **_: Any) -> list[Evaluation]:
            if not isinstance(output, dict):
                return []
            measured = cast(dict[str, float], cast(dict[str, Any], output)["scores"])
            return [Evaluation(name=name, value=value) for name, value in measured.items()]

        dataset = client.get_dataset(self._dataset)
        dataset.run_experiment(
            name=self._dataset,
            run_name=run.name,
            description="Real-model RAG eval run",
            task=task,
            evaluators=[scores],
            metadata=dict(run.metadata),
            max_concurrency=4,
        )
        client.flush()


def dataset_runs_from_env(
    env: Mapping[str, str], err: TextIO
) -> NoDatasetRuns | LangfuseDatasetRuns:
    """Langfuse when both keys are set, else nothing."""
    public_key = env.get("LANGFUSE_PUBLIC_KEY", "")
    secret_key = env.get("LANGFUSE_SECRET_KEY", "")
    if not public_key or not secret_key:
        print("amp eval: no Langfuse keys; the run is not recorded as a dataset run", file=err)
        return NoDatasetRuns()
    client = Langfuse(
        public_key=public_key,
        secret_key=secret_key,
        base_url=env.get("LANGFUSE_BASE_URL") or DEFAULT_BASE_URL,
    )
    return LangfuseDatasetRuns(client)
