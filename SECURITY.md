# Security policy

AMP's security claims are that no agent ever holds a real model key, that agents in microVMs reach nothing their egress policy does not allow, and that the model sees pseudonyms instead of the personal data in a request. What AMP does not protect against is listed in [docs/limits.md](docs/limits.md).

## Reporting a vulnerability

Please report vulnerabilities privately: on this repository's **Security** tab, choose **Report a vulnerability** ([GitHub private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)). Do not open a public issue for it.

A report helps most with:

- what an attacker controls (an agent's task, a visitor of the live demo, a pull request, a pod in the cluster);
- what they reach that they should not (a credential, a host, another run's data, personal data in clear text at the model);
- the steps or a test that shows it.

You will get an answer within a week. A confirmed vulnerability is fixed in private, released, and then published as a GitHub security advisory that credits you, unless you ask not to be named.

## In scope

- The model path: the forwarder, the PII service, the key proxy with its token refresher, and the container backend's Worker in its forwarder role.
- The sandbox service and both backends: microVM run pods, their NetworkPolicies and the gate; lite mode's containers and host firewall.
- The live demo on Cloudflare: its limits, budget, kill switch and Turnstile check.
- The CI workflows: who can mint an OIDC token, publish an image or reach a credential.
- `./setup` and `./teardown`, and the images published to `ghcr.io/pmkdev/amp-*`.

The microVM itself, and the box around each agent, are [agent-microbox](https://github.com/pmkDev/agent-microbox)'s: report a weakness of the box there, through its own private vulnerability reporting.

## Supported versions

Only the latest commit on `main` and the images published from it are supported.
