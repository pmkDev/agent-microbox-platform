"""A minimal Kubernetes API client for the microVM backend, on Python's standard library.

The backend needs a handful of calls (create, get, list and delete Jobs and ConfigMaps,
list Pods, read a container's log), so it speaks the REST API directly instead of adding
a client library to the sandbox service.

- :meth:`KubernetesApi.in_cluster` is the sandbox service's own identity: its mounted
  service-account token (re-read for every call, so the kubelet's rotation is picked up)
  and the cluster CA.
- :meth:`KubernetesApi.at` talks to an already authenticated endpoint, such as
  ``kubectl proxy`` on loopback for the T2 tests.
"""

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import cast

_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class KubernetesError(Exception):
    """The API server could not be reached or answered something unusable."""


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes

    def json(self) -> dict[str, object]:
        try:
            document = cast(object, json.loads(self.body))
        except ValueError as error:
            raise KubernetesError(f"the API server answered {self.status} without JSON") from error
        if not isinstance(document, dict):
            raise KubernetesError(f"the API server answered {self.status} with a non-object")
        return cast(dict[str, object], document)

    def message(self) -> str:
        """The API server's own reason, for an error message."""
        try:
            return f"{self.status} {self.json().get('message', '')}".strip()
        except KubernetesError:
            return str(self.status)


class KubernetesApi:
    """REST calls against one API server endpoint."""

    def __init__(
        self,
        base_url: str,
        *,
        token_file: Path | None = None,
        context: ssl.SSLContext | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must be an http(s) URL")
        self._base = base_url.rstrip("/")
        self._token_file = token_file
        self._context = context
        self._timeout_s = timeout_s
        # No proxy from the environment: the API server is reached directly.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )

    @classmethod
    def in_cluster(cls, service_account: Path = _SERVICE_ACCOUNT) -> "KubernetesApi":
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if not host:
            raise KubernetesError("not in a cluster: KUBERNETES_SERVICE_HOST is not set")
        authority = f"[{host}]" if ":" in host else host
        context = ssl.create_default_context(cafile=str(service_account / "ca.crt"))
        return cls(
            f"https://{authority}:{port}",
            token_file=service_account / "token",
            context=context,
        )

    @classmethod
    def at(cls, base_url: str) -> "KubernetesApi":
        """An endpoint that needs no credential of ours, e.g. ``kubectl proxy``."""
        return cls(base_url)

    def call(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        query: dict[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> Answer:
        url = f"{self._base}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self._token_file is not None:
            try:
                token = self._token_file.read_text().strip()
            except OSError as error:
                raise KubernetesError(f"cannot read the service-account token: {error}") from error
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310 - http(s) checked
        try:
            with self._opener.open(request, timeout=timeout_s or self._timeout_s) as answer:
                return Answer(answer.status, answer.read())
        except urllib.error.HTTPError as error:
            return Answer(error.code, error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise KubernetesError(
                f"the API server at {self._base} cannot be reached: {error}"
            ) from error
