# amp-charts

T1 checks of AMP's Helm charts, without a cluster: the spec's NetworkPolicies, decided on the charts as `./setup` applies them. The same expectations are probed in a real cluster in T2 by [`deploy/check-network-policies.sh`](../../deploy/check-network-policies.sh).

- `amp_charts.render`: AMP's own releases of [`deploy/helmfile.yaml`](../../deploy/helmfile.yaml) (local charts, `condition` honoured) rendered with `helm template` and the release's values files. `*.gotmpl` values are rendered first with the state values as `.Values`, through helm in a throwaway chart; the state values are the helmfile's default environment plus what a test sets, as `./setup` passes them. Third-party releases (Redis, Postgres, the Prometheus stack, Langfuse) are not rendered.
- `amp_charts.policy`: what the rendered NetworkPolicies allow, by Kubernetes's rules: pod and namespace selectors (`matchLabels`, `matchExpressions`), `ipBlock` with `except`, numeric, named and ranged ports, default `policyTypes`; a connection needs the source's egress and the destination's ingress. AMP's pods are the rendered workloads with all their labels; third-party pods are given the labels their charts set, as the probe pods wear them.

Its tests also check `.github/workflows/images.yml`, which publishes the images these charts can reference by digest ([Published images](../../docs/setup.md#published-images)): which runs publish and sign, which job may write packages or mint an OIDC token, that the scan comes first and is the required check `images`, that every Dockerfile is published under one name, and the push and verify steps run with stand-in tools (`tests/test_images_workflow.py`, with amp-eval's GitHub expression evaluator). `tests/test_workflow_triggers.py` checks when all workflows run: `push` only on `main`, and the required checks on every pull request, under names no other job has. `tests/test_t2_gate.py` checks that the two slow checks skip their platform run for text and images only. `tests/test_live_demo_workflow.py` checks [which `live-demo` workflow run waits for which](../../docs/live-demo.md#which-workflow-run-waits-for-which).

helm is the version pinned in [`deploy/pins.env`](../../deploy/pins.env): `AMP_HELM` names a binary; else the one `./setup` installed, if it reports the pinned version; else it is downloaded once from get.helm.sh into `~/.cache/amp-charts` and refused unless its SHA-256 matches the pin. Without helm the tests fail, they never skip.

```sh
uv run pytest packages/amp-charts
```

PyYAML reads helm's output and the helmfile; it was already in `uv.lock` (through spaCy).
