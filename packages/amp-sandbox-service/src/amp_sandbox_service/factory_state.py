"""A run's factory state: the versions that determined its behaviour (GLOSSARY.md;
``docs/run-interface.md``, Factory state).

Each value comes from what was used: the records of the box (agent-microbox's events, which
nothing inside the box writes), the answers in the run's model traffic, and what this service
itself holds. A value that was not observed is ``unknown`` with the reason, never the
configured one. The reasons name nothing of the single run, so that two runs with the same
setup have the same ``state``.

The record is stored when the run is accepted, so that a run whose service ends before it
has one too, and stored again when the run has ended.
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from amp_sandbox.backend import AgentDefinition, RunStatus

from amp_sandbox_service.storage import ObjectStore
from amp_sandbox_service.upstream import Upstream

#: The version of the record.
SCHEMA_VERSION = 1
#: The output's name, and the file in the run's folder.
OUTPUT = "factory_state"
_FILE = "factory-state.json"
_COMMIT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
#: How ``./setup`` marks a checkout that is more than its commit.
_CHANGED = "+changes"
_DIGEST_REFERENCE = re.compile(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
#: The statuses with which a run ends before there is a box. ``PACKAGES_REJECTED`` is also the
#: end of a box whose agent needed another package: see :func:`_booted`.
_NO_BOX = frozenset(
    {
        RunStatus.POLICY_REJECTED,
        RunStatus.HOOK_BLOCKED,
        RunStatus.IMAGE_REJECTED,
        RunStatus.TOOLCHAIN_REJECTED,
        RunStatus.PACKAGES_REJECTED,
    }
)

_NOT_ENDED = (
    "the run had not ended when this was written: it was still going on, its service restarted"
    " before it ended, or the record of its end could not be stored"
)
_NO_BOX_REASON = "the run ended before a box was started"

Value = dict[str, object]
Event = Mapping[str, object]


def factory_state_key(run_id: str) -> str:
    return f"runs/{run_id}/{_FILE}"


def _known(value: object) -> Value:
    return {"value": value}


def _unknown(reason: str) -> Value:
    return {"value": None, "unknown": reason}


@dataclass(frozen=True)
class ModelsAnswered:
    """What the run's model traffic says: the models that answered, or why that is not known."""

    names: tuple[str, ...] = ()
    unknown: str | None = None


def _events(data: bytes) -> list[Event]:
    found: list[Event] = []
    for line in data.splitlines():
        try:
            record: object = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            found.append(cast(Event, record))
    return found


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value) if isinstance(value, dict) else {}


def _matching(pattern: re.Pattern[str], value: object) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def amp_commit_value(deployed: str) -> Value:
    """AMP's configuration commit, as ``./setup`` named it when it installed this service."""
    if _COMMIT.fullmatch(deployed):
        return _known(deployed)
    commit = deployed.removesuffix(_CHANGED)
    if commit != deployed and _COMMIT.fullmatch(commit):
        return _unknown(
            f"AMP was installed from a checkout of {commit} with changes that were not committed"
        )
    return _unknown("AMP was not installed by ./setup from a git checkout, which names its commit")


def _start_commit(started: Event | None) -> Value:
    if started is not None:
        # The checkout's own commit, or the commit the box was started on.
        policy = _mapping(_mapping(started.get("policy")).get("project_policy"))
        for value in (started.get("start_commit"), policy.get("commit")):
            if commit := _matching(_COMMIT, value):
                return _known(commit)
    return _unknown("the sandbox backend reported no start commit that a box was given")


def _microbox_version(started: Event | None) -> Value:
    if started is not None and (version := _matching(_VERSION, started.get("cli_version"))):
        return _known(version)
    return _unknown(
        "no microbox reported its version: the run ended before it did, or the sandbox backend"
        " does not use agent-microbox"
    )


def _image(events: list[Event]) -> Value:
    for event in events:
        if event.get("type") == "image_verified" and (
            image := _matching(_DIGEST_REFERENCE, event.get("image"))
        ):
            return _known(image)
        if event.get("type") == "image_unverified":
            return _unknown("a development image was booted, which has no verified digest")
    return _unknown(
        "no verified image was reported: the run ended before that, or the sandbox backend"
        " cannot see the digest of the image it runs"
    )


def _booted(events: list[Event]) -> bool:
    """Whether a run that ended with ``PACKAGES_REJECTED`` had a box: agent-microbox had checked
    its image and did not refuse the packages itself, which it does after that check and before
    the box."""
    types = {event.get("type") for event in events}
    return not types.isdisjoint({"image_verified", "image_unverified"}) and (
        RunStatus.PACKAGES_REJECTED.label not in types
    )


def _toolchains(started: Event | None, events: list[Event]) -> Value:
    if started is None:
        return _unknown("the sandbox backend did not report what the box was given")
    asked = _mapping(started.get("policy")).get("toolchains")
    wanted = cast(list[object], asked) if isinstance(asked, list) else []
    names = {f"{_mapping(each).get('name')}@{_mapping(each).get('version')}" for each in wanted}
    bundles = {
        str(event.get("toolchain")): bundle
        for event in events
        if event.get("type") == "toolchain_verified"
        and (bundle := _matching(_DIGEST_REFERENCE, event.get("bundle")))
    }
    copied = {str(e.get("toolchain")) for e in events if e.get("type") == "toolchain_copied"}
    if not names <= (bundles.keys() & copied):
        return _unknown(
            "not every toolchain the run asked for was reported as verified and copied into its box"
        )
    return _known(
        [
            {
                "name": name.partition("@")[0],
                "version": name.partition("@")[2],
                "bundle": bundles[name],
            }
            for name in sorted(names)
        ]
    )


def _model_upstream(first: Upstream, last: Upstream) -> Value:
    """The upstream of the run, read at its start and at its end."""
    if first.name is None or last.name is None:
        return _unknown("the platform did not name the key proxy's upstream")
    if first.leaving is not None or last.leaving is not None or first != last:
        return _unknown(
            "a switch of the key proxy's upstream was not complete at the run's start or end, or"
            " one was seen in between"
        )
    return _known(first.name)


def _definition(agent: AgentDefinition) -> Value:
    return _known(
        {
            "name": agent.name,
            "image": agent.image,
            "profiles": list(agent.profiles),
            "secret_source": agent.secret_source,
            "model": agent.model,
        }
    )


class FactoryState:
    """One run's record. It is stored when made, with what is known by then."""

    def __init__(
        self, store: ObjectStore, run_id: str, agent: AgentDefinition, amp_commit: str
    ) -> None:
        self.key = factory_state_key(run_id)
        self._store = store
        self._run_id = run_id
        self._agent = agent
        self._amp_commit = amp_commit
        self._write({name: _unknown(_NOT_ENDED) for name in _OBSERVED})

    def complete(
        self,
        events: bytes,
        status: RunStatus,
        models: ModelsAnswered,
        upstreams: tuple[Upstream, Upstream],
    ) -> None:
        """Store the record of the run that has ended with ``status``: ``events`` are its
        box's, empty when none came back, and ``upstreams`` the model upstream at its start
        and at its end."""
        records = _events(events)
        started = next((e for e in records if e.get("type") == "run_started"), None)
        if status in _NO_BOX and not (status is RunStatus.PACKAGES_REJECTED and _booted(records)):
            box = {name: _unknown(_NO_BOX_REASON) for name in _OF_THE_BOX}
            # A binary that refused the run has said its version all the same.
            if (version := _microbox_version(started))["value"] is not None:
                box["microbox_version"] = version
        else:
            box = {
                "start_commit": _start_commit(started),
                "microbox_version": _microbox_version(started),
                "agent_image": _image(records),
                "toolchains": _toolchains(started, records),
            }
        answered = (
            _known(sorted(models.names)) if models.unknown is None else _unknown(models.unknown)
        )
        self._write({**box, "models": answered, "model_upstream": _model_upstream(*upstreams)})

    def complete_without_a_box(self) -> None:
        """Store the record of a run that was stopped before its turn: nothing of it ran."""
        self._write({name: _unknown(_NO_BOX_REASON) for name in _OBSERVED})

    def _write(self, observed: Mapping[str, Value]) -> None:
        state = {
            "amp_commit": amp_commit_value(self._amp_commit),
            "agent_definition": _definition(self._agent),
            "skills": _unknown(
                "AMP gives an agent no skills of its own and does not see which ones it loads:"
                " a repository's are part of the start commit, an image's of the agent image"
            ),
            **observed,
        }
        record = {
            "schema_version": SCHEMA_VERSION,
            "run_id": self._run_id,
            "state": {name: state[name] for name in FIELDS},
        }
        self._store.put(self.key, json.dumps(record, indent=2).encode() + b"\n")


_OF_THE_BOX = ("start_commit", "microbox_version", "agent_image", "toolchains")
_OBSERVED = (*_OF_THE_BOX, "models", "model_upstream")
#: The fields of ``state``, all documented in docs/run-interface.md.
FIELDS = (
    "amp_commit",
    "microbox_version",
    "agent_image",
    "toolchains",
    "models",
    "model_upstream",
    "agent_definition",
    "skills",
    "start_commit",
)
