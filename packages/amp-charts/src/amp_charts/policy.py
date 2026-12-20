"""What rendered NetworkPolicies allow, by Kubernetes's rules, without a cluster.

A connection from a pod to a pod (or to an address outside the cluster) on a TCP port is
allowed when the source's egress allows it and the destination's ingress allows it. A
direction is open for a pod that no policy of that type selects, and otherwise open when
one rule of one selecting policy matches: a peer (``podSelector`` in the policy's
namespace, ``namespaceSelector``, both, or ``ipBlock`` with ``except``) and a port
(numeric, named after a container port, or a range with ``endPort``). A rule without
``to``/``from`` matches every peer, one without ``ports`` every port. Namespaces carry
only ``kubernetes.io/metadata.name``, as on k3s.

This is the steady state only: deploy/check-network-policies.sh probes the real
enforcement in T2, including what the controller does in a new pod's first seconds.
"""

import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

Manifest = dict[str, Any]
_WORKLOADS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "Job", "ReplicaSet"})


@dataclass(frozen=True)
class Pod:
    """A pod by its namespace and labels, and the names of its container ports."""

    name: str
    namespace: str
    labels: Mapping[str, str]
    ports: Mapping[str, int] = field(default_factory=dict[str, int])


@dataclass(frozen=True)
class Address:
    """An address outside every pod: the internet, the API server, a host."""

    ip: str


Peer = Pod | Address


def _selects(selector: Mapping[str, Any] | None, labels: Mapping[str, str]) -> bool:
    """Whether a label selector matches ``labels`` (an empty selector matches all)."""
    if selector is None:
        return True
    match_labels = cast(Mapping[str, str], selector.get("matchLabels") or {})
    if any(labels.get(key) != str(value) for key, value in match_labels.items()):
        return False
    for expression in cast(list[Mapping[str, Any]], selector.get("matchExpressions") or []):
        key, operator = expression["key"], expression["operator"]
        values = [str(v) for v in cast(list[Any], expression.get("values") or [])]
        present = key in labels
        if operator == "In" and not (present and labels[key] in values):
            return False
        if operator == "NotIn" and present and labels[key] in values:
            return False
        if operator == "Exists" and not present:
            return False
        if operator == "DoesNotExist" and present:
            return False
    return True


def _namespace_labels(namespace: str) -> dict[str, str]:
    return {"kubernetes.io/metadata.name": namespace}


def _peer_matches(rule_peer: Mapping[str, Any], policy_namespace: str, peer: Peer) -> bool:
    block = cast(Mapping[str, Any] | None, rule_peer.get("ipBlock"))
    if block is not None:
        if not isinstance(peer, Address):
            return False  # pod addresses are not modelled; AMP's policies name pods by label
        ip = ipaddress.ip_address(peer.ip)
        if ip not in ipaddress.ip_network(block["cidr"]):
            return False
        return not any(
            ip in ipaddress.ip_network(cidr) for cidr in cast(list[str], block.get("except") or [])
        )
    if isinstance(peer, Address):
        return False
    pod_selector = cast(Mapping[str, Any] | None, rule_peer.get("podSelector"))
    namespace_selector = cast(Mapping[str, Any] | None, rule_peer.get("namespaceSelector"))
    if namespace_selector is None:
        in_namespace = peer.namespace == policy_namespace
    else:
        in_namespace = _selects(namespace_selector, _namespace_labels(peer.namespace))
    return in_namespace and _selects(pod_selector, peer.labels)


def _port_matches(rule_ports: list[Mapping[str, Any]] | None, port: int, target: Peer) -> bool:
    if not rule_ports:
        return True
    for rule_port in rule_ports:
        if rule_port.get("protocol", "TCP") != "TCP":
            continue
        number = rule_port.get("port")
        if number is None:
            return True
        if isinstance(number, str) and not number.isdigit():
            if isinstance(target, Pod) and target.ports.get(number) == port:
                return True
            continue
        low = int(number)
        high = int(rule_port.get("endPort", low))
        if low <= port <= high:
            return True
    return False


class Policies:
    """The NetworkPolicies among ``manifests``."""

    def __init__(self, manifests: Iterable[Manifest]) -> None:
        self._policies = [m for m in manifests if m.get("kind") == "NetworkPolicy"]

    def _selecting(self, pod: Pod, direction: str) -> list[Manifest]:
        found: list[Manifest] = []
        for policy in self._policies:
            spec = cast(Mapping[str, Any], policy.get("spec") or {})
            if policy["metadata"]["namespace"] != pod.namespace:
                continue
            types = cast(list[str] | None, spec.get("policyTypes"))
            if types is None:
                types = ["Ingress"] + (["Egress"] if "egress" in spec else [])
            if direction in types and _selects(spec.get("podSelector") or {}, pod.labels):
                found.append(policy)
        return found

    def _allows(self, pod: Pod, direction: str, peer: Peer, port: int, target: Peer) -> bool:
        selecting = self._selecting(pod, direction)
        if not selecting:
            return True
        key, peers_key = ("egress", "to") if direction == "Egress" else ("ingress", "from")
        for policy in selecting:
            namespace = policy["metadata"]["namespace"]
            spec = cast(Mapping[str, Any], policy.get("spec") or {})
            rules = cast(list[Mapping[str, Any]], spec.get(key) or [])
            for rule in rules:
                peers = cast(list[Mapping[str, Any]] | None, rule.get(peers_key))
                peer_ok = not peers or any(_peer_matches(p, namespace, peer) for p in peers)
                ports = cast(list[Mapping[str, Any]] | None, rule.get("ports"))
                if peer_ok and _port_matches(ports, port, target):
                    return True
        return False

    def egress_allows(self, source: Pod, destination: Peer, port: int) -> bool:
        """Whether the source's egress policies let it open ``destination:port``."""
        return self._allows(source, "Egress", destination, port, destination)

    def ingress_allows(self, source: Peer, destination: Pod, port: int) -> bool:
        """Whether the destination's ingress policies admit ``source`` on ``port``."""
        return self._allows(destination, "Ingress", source, port, destination)

    def connects(self, source: Pod, destination: Peer, port: int) -> bool:
        """Whether a TCP connection from ``source`` to ``destination:port`` gets through."""
        if not self.egress_allows(source, destination, port):
            return False
        return isinstance(destination, Address) or self.ingress_allows(source, destination, port)


def workload_pods(manifests: Iterable[Manifest]) -> dict[str, Pod]:
    """The pods the rendered workloads (and bare pods) start, by workload name."""
    pods: dict[str, Pod] = {}
    for manifest in manifests:
        kind = manifest.get("kind")
        metadata = cast(Mapping[str, Any], manifest.get("metadata") or {})
        if kind in _WORKLOADS:
            template = cast(Mapping[str, Any], manifest["spec"]["template"])
        elif kind == "Pod":
            template = manifest
        else:
            continue
        template_metadata = cast(Mapping[str, Any], template.get("metadata") or {})
        spec = cast(Mapping[str, Any], template.get("spec") or {})
        ports = {
            str(port["name"]): int(port["containerPort"])
            for container in cast(list[Mapping[str, Any]], spec.get("containers") or [])
            for port in cast(list[Mapping[str, Any]], container.get("ports") or [])
            if "name" in port
        }
        labels = {
            str(k): str(v)
            for k, v in cast(Mapping[str, Any], template_metadata.get("labels") or {}).items()
        }
        pods[str(metadata["name"])] = Pod(
            str(metadata["name"]), str(metadata["namespace"]), labels, ports
        )
    return pods
