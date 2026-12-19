# Limits

What AMP does **not** protect against, and what it only proves indirectly. Knowing the edges is part of the security model. agent-microbox's own limits ([its docs/limits.md](https://github.com/pmkDev/agent-microbox/blob/main/docs/limits.md)) apply inside every box.

## Network limits

- **A new pod is unfiltered for a few seconds.** k3s's NetworkPolicy controller (kube-router) filters a pod's traffic only once it has programmed that pod's rules, a few seconds after the pod starts. Until then the pod's egress is open: a probe pod in `amp` reached the internet (`1.1.1.1:443`) in its first second, although the namespace's default deny and its own policy forbid it. Ingress to other pods stays closed in that window, because their policies admit only pods they already know. `deploy/check-network-policies.sh` waits 20 s before it probes, so it tests the steady state, not the window. **Needed before agents run in pods** (microVM backend, [#18](https://github.com/pmkDev/agent-microbox-platform/issues/18)): a run pod must not start its workload until its policy is enforced, for example an init container that proves egress is blocked (a connection to an outside address and to the key proxy fails) and only then lets the forwarder and microbox start, and fails the run if the proof does not come within a deadline.
- **The key proxy can reach cluster DNS.** Every AMP pod gets egress to CoreDNS (`amp-base`'s `allow-dns`), the key proxy too, because it resolves its upstream's name. CoreDNS forwards names it does not serve to the node's resolvers, so a compromised key proxy could carry its credential out in DNS queries. NetworkPolicies cannot filter by name. Closing it needs the key proxy to reach its upstream without DNS (an address in its configuration) or a CoreDNS policy that answers its pods only for the upstream's name.

## Secret limits

- **The no-real-key check is a pattern match.** `deploy/check-no-real-key.sh` proves that every Opaque Secret value in `amp` and `amp-runs` is a `dummy-…` value and that nothing in the cluster's Secrets, ConfigMaps, Helm release records and pod specs looks like an Anthropic key (`sk-ant-…`). A real credential of another shape outside AMP's namespaces is not recognised.
- **Redis and Postgres have no real password.** The pseudonym mapping's Redis has none and the RAG agent's Postgres has `dummy-postgres-0000`. Their only protection is the NetworkPolicy that admits the PII service, respectively the RAG agent, alone, plus Kubernetes access control: whoever can exec into a pod or create pods in `amp` can read them.
