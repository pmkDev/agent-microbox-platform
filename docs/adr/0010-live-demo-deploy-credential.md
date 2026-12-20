# ADR-0010: The live demo's deploy credential

- Status: accepted (maintainer decision, 2026-12-20; a deliberate deviation from "short-lived credentials" in the spec and ADR-0006)
- Date: 2026-12-20
- Spec: [Live demo](../spec/amp.md#live-demo-lite-mode-on-cloudflare) ("Deployment happens only from CI with short-lived credentials"); ADR-0006; ticket [#22](https://github.com/pmkDev/agent-microbox-platform/issues/22)

## Context

The live demo deploys from CI only. The spec asks for short-lived credentials, as CI's real-model evals get from Anthropic's Workload Identity Federation with GitHub's OIDC token (ADR-0006).

Cloudflare offers no such exchange for deploying Workers, as far as the pinned tools show (developers.cloudflare.com was not reachable while this was written, so this rests on the code, not the docs):

- wrangler 4.173.1, which deploys the Worker and its containers, authenticates with `CLOUDFLARE_API_TOKEN`, a global API key with `CLOUDFLARE_EMAIL`, or an interactive OAuth login. It reads no OIDC token and has no token exchange. (Its `oidc_tokens` and `federated_credentials` are bindings a deployed Worker uses to call other services, not deploy authentication.)
- The Cloudflare API's own types (the `cloudflare` package 5.2.0 that wrangler pins) show API tokens with `expires_on`, `not_before` and a `condition.request_ip` allow list, and no GitHub or OIDC federation for API access (OIDC appears only for Zero Trust Access identity providers).

Minting a short-lived token in each job would need a long-lived token that may create tokens ("API Tokens: Edit"), which can create a token for anything in the account: a wider credential than the one it replaces.

## Decision

- The deploy uses one Cloudflare **account API token**, `CLOUDFLARE_API_TOKEN`, held only as a secret of the GitHub environment `live-demo`:
  - scoped to this one account and to what a deploy needs: Workers Scripts edit, Workers KV Storage edit, Containers edit (the image registry included), Account Settings read; no zone, DNS, Access, R2, D1 or token permissions;
  - with an expiry date (`expires_on`, at most 90 days ahead) and renewed by the maintainer before then; an expired token fails the deploy, it never silently keeps working;
  - no client IP condition: GitHub-hosted runners have no fixed addresses.
- The environment `live-demo` has the maintainer as required reviewer and allows deployments from `main` only; the workflow's jobs run only on `main` (`if: github.ref == 'refs/heads/main'`) and `deploy/live-demo.sh` refuses to run outside GitHub Actions or off `main`. Each deploy therefore needs the maintainer's approval of a commit already on `main`.
- The sandbox API's token (`API_TOKEN`), which only the post-deploy egress contract test needs, is made fresh by each deploy job and replaced by a value nobody keeps when the job ends: the one credential that is short-lived.
- The model key, the Turnstile secret, the Langfuse keys and the Slack webhook are Worker secrets uploaded by the deploy job from the same environment; they are not deploy credentials.

## Consequences

- The deploy credential lives up to 90 days, not minutes. Its blast radius is the demo's account: whoever holds it can replace the Worker, its containers and its KV flag, and with them read the Worker's secrets at run time (the demo key, $20 a month at most; the Turnstile secret; the Langfuse and Slack credentials). The account should hold nothing but the demo.
- The maintainer renews the token by hand and updates the secret (docs/live-demo.md). A calendar reminder is part of the setup.
- If Cloudflare offers OIDC federation for API tokens later, this ADR is superseded: the workflow gets `id-token: write` and the stored token goes away.
