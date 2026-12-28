# The image each run's container starts from (lite mode, ADR-0003). It holds what the
# scripted agents and a coding task need (sh, git, curl, python3) and runs the agent as
# a non-root user. No package is installed at build time: buildpack-deps' scm variant
# already has git, curl, ca-certificates and python3, so the image is exactly the pinned
# base plus the lines below, and Claude Code.
#
# AGENT chooses what the image holds: `scripted` (the default) has only what the scripted
# agents need; `claude` has Claude Code too, and local lite mode builds it on the user's own
# machine (wrangler.jsonc). The default is the one without, because images.yml publishes it
# from main and Claude Code is not ours to pass on; the live demo, which never runs it, is
# spared its 330 MB as well.
#
# HTTPS from the container is intercepted and re-signed with the Cloudflare Containers CA,
# which the runtime mounts at /etc/cloudflare/certs/cloudflare-containers-ca.crt when the
# container starts. The link below puts it into the system trust store as soon as
# amp-sandbox-prepare runs update-ca-certificates, before the agent's first command.
#
# The base: the 2026-12-19 build, pinned 2026-12-20, younger than 3 days because it fixes
# the image scan's HIGH findings (AGENTS.md, Pins; images.yml): openssl 3.5.10-1~deb13u1,
# libc6 2.41-12+deb13u6, passwd 1:4.17.5-0+deb13u1. The commit that pinned it names the CVEs.
ARG AGENT=scripted
FROM docker.io/library/buildpack-deps:trixie-scm@sha256:89616a31658cb4824ce7265ae639c9240d91662ac28a88538e644b5ae277e02f AS scripted

# The agent: UID 10001, its own group, no sudo. The Worker runs every agent command as it.
RUN useradd --uid 10001 --user-group --create-home --shell /bin/sh agent \
    && ln -s /etc/cloudflare/certs/cloudflare-containers-ca.crt \
        /usr/local/share/ca-certificates/cloudflare-containers-ca.crt \
    && install -d -m 0755 -o agent -g agent /workspace \
    && install -d -m 0700 -o root -g root /opt/amp
COPY --chmod=0755 amp-sandbox-prepare amp-sandbox-diff /usr/local/bin/
WORKDIR /workspace
CMD ["sleep", "infinity"]

# Claude Code from npm, which checks every package against the registry's integrity hash and
# runs no install script here. Only the program itself goes on, which needs no Node.js, with
# its package.json, by which the image scan knows it.
FROM docker.io/library/node:26.15.1-trixie-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e AS claude-code
# The version that microbox-claude has in full mode at the time of the pin; Renovate moves
# each on its own.
# renovate: datasource=npm depName=@anthropic-ai/claude-code
ARG CLAUDE_CODE_VERSION=2.1.358
RUN set -eux; \
    cd /tmp; \
    npm install --ignore-scripts --no-fund --no-audit --no-update-notifier \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"; \
    install -D -m 0755 node_modules/@anthropic-ai/claude-code-linux-x64/claude /out/claude; \
    install -m 0644 node_modules/@anthropic-ai/claude-code/package.json /out/package.json; \
    test "$(/out/claude --version | cut -d' ' -f1)" = "${CLAUDE_CODE_VERSION}"

FROM scripted AS claude
COPY --from=claude-code /out/ /usr/local/lib/node_modules/@anthropic-ai/claude-code/
RUN ln -s ../lib/node_modules/@anthropic-ai/claude-code/claude /usr/local/bin/claude \
    && install -d -m 0755 /etc/claude-code
# As in microbox-claude: no permission prompts and no sandbox of Claude Code's own, because
# the container is the boundary; no self-update and no other traffic than the model's. Root's,
# so the agent cannot change it.
COPY --chmod=0644 claude-managed-settings.json /etc/claude-code/managed-settings.json

FROM ${AGENT}
