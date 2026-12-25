"""Agent definitions, loaded only from the deployed configuration file.

The file stands in for the Helm-rendered ConfigMap. It is TOML::

    [agents.claude-code]
    image = "microbox-claude"
    profiles = ["amp-host-service"]
    secret_source = "key-proxy"

Every key is required and no other key is allowed, except ``model``: the one model an agent
that takes a model works with. A file that does not match stops the service at startup rather
than running agents with a guessed definition.
"""

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from amp_sandbox.backend import AgentDefinition

_FIELDS = frozenset({"image", "profiles", "secret_source"})
# A model id, or an Ollama tag.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")


class ConfigError(Exception):
    """The agent definition file is missing, unreadable or not as specified."""


def load_agent_definitions(path: Path) -> Mapping[str, AgentDefinition]:
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"cannot read agent definitions from {path}: {error}") from error
    if set(document) != {"agents"} or not isinstance(document["agents"], dict):
        raise ConfigError(f"{path}: expected exactly one [agents.<name>] table per agent")
    agents = cast(dict[str, object], document["agents"])
    return {name: _definition(path, name, entry) for name, entry in agents.items()}


def _definition(path: Path, name: str, entry: object) -> AgentDefinition:
    if not isinstance(entry, dict):
        raise ConfigError(f"{path}: agents.{name} must be a table")
    fields = cast(dict[str, object], entry)
    if frozenset(fields) - {"model"} != _FIELDS:
        raise ConfigError(
            f"{path}: agents.{name} must have exactly {sorted(_FIELDS)}, and may have model"
        )
    model = fields.get("model")
    if model is not None and not (isinstance(model, str) and _MODEL.fullmatch(model)):
        raise ConfigError(f"{path}: agents.{name}.model must be the name of a model")
    image, profiles, secret_source = fields["image"], fields["profiles"], fields["secret_source"]
    if not isinstance(image, str) or not image:
        raise ConfigError(f"{path}: agents.{name}.image must be a non-empty string")
    if not isinstance(secret_source, str) or not secret_source:
        raise ConfigError(f"{path}: agents.{name}.secret_source must be a non-empty string")
    if not isinstance(profiles, list):
        raise ConfigError(f"{path}: agents.{name}.profiles must be a list of strings")
    names = cast(list[object], profiles)
    if not all(isinstance(profile, str) and profile for profile in names):
        raise ConfigError(f"{path}: agents.{name}.profiles must be a list of strings")
    return AgentDefinition(
        name=name,
        image=image,
        profiles=tuple(cast(list[str], names)),
        secret_source=secret_source,
        model=model,
    )
