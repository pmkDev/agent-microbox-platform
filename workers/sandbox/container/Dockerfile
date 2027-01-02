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

# Claude Code from npm: the package that holds the program for this platform, which needs no
# Node.js. Docker fetches it itself, not a build step: those run behind lite mode's host
# firewall, where a DNS server with a private address cannot be reached.
FROM scripted AS claude-code
# The version that microbox-claude has in full mode at the time of the pin; Renovate moves
# each on its own. The checksum is updated by hand.
# renovate: datasource=npm depName=@anthropic-ai/claude-code-linux-x64
ARG CLAUDE_CODE_VERSION=2.1.358
ADD --checksum=sha256:2da49c7c61ec87f27789f9f2e0cbd40b39a1dffa156f10df74c3e674cd83368a \
  https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-${CLAUDE_CODE_VERSION}.tgz /tmp/claude.tgz
RUN set -eux; \
    mkdir /out; \
    tar -xzf /tmp/claude.tgz -C /out --strip-components 1 --no-same-owner; \
    chmod 0755 /out/claude; \
    test "$(/out/claude --version | cut -d' ' -f1)" = "${CLAUDE_CODE_VERSION}"

# The toolchains a repository can name (.amp.toml, ADR-0021): agent-microbox's own bundles, by
# the digests that its release MICROBOX_RELEASE pins (images/toolchain-digests.json there), as in
# full mode. ./setup checks their signatures before it builds this image (deploy/lite.sh). They
# change with agent-microbox's release only: raise that and the digests together
# (packages/amp-sandbox/tests/test_microbox_pin.py).
# MICROBOX_RELEASE=v0.4.0
FROM ghcr.io/pmkdev/microbox-toolchain-node@sha256:3a026aaf976216db68a760cdce79b60eb280088ee85066343d35ec948d47b4b4 AS toolchain-node
FROM ghcr.io/pmkdev/microbox-toolchain-python@sha256:86aa5932a2a0271a5cffea4a8c7e8da8496b0702b3a4de008dc5fe870f25d43f AS toolchain-python
FROM ghcr.io/pmkdev/microbox-toolchain-rust@sha256:61b0eba8e35d50a0d5e80a44c61e90a2c586b04649e0fe9331e9a931a999a72b AS toolchain-rust
FROM ghcr.io/pmkdev/microbox-toolchain-rust@sha256:5a694a4cffc1f30b8b7e753d02db77589fd4a10ce74e8cfd9bac823c1e67fbd2 AS toolchain-rust-1-100

# As microbox copies them into a box: root's, nobody else can write them, nothing is set-id.
# Closed: amp-sandbox-prepare opens the ones that the run's repository names.
FROM scripted AS toolchains
RUN install -d -m 0755 /opt/microbox /opt/microbox/toolchains \
    && install -d -m 0700 /opt/microbox/toolchains/node /opt/microbox/toolchains/python \
        /opt/microbox/toolchains/rust
COPY --from=toolchain-node --chown=0:0 / /opt/microbox/toolchains/node/22.24.0/
COPY --from=toolchain-python --chown=0:0 / /opt/microbox/toolchains/python/3.13.18/
COPY --from=toolchain-rust --chown=0:0 / /opt/microbox/toolchains/rust/1.97.0/
COPY --from=toolchain-rust-1-100 --chown=0:0 / /opt/microbox/toolchains/rust/1.100.1/
RUN chmod -R u-s,g-s,go-w /opt/microbox/toolchains \
    && chmod 0700 /opt/microbox/toolchains/*/*

FROM scripted AS claude
COPY --from=toolchains /opt/microbox/ /opt/microbox/
COPY --from=claude-code /out/ /usr/local/lib/node_modules/@anthropic-ai/claude-code-linux-x64/
RUN ln -s ../lib/node_modules/@anthropic-ai/claude-code-linux-x64/claude /usr/local/bin/claude \
    && install -d -m 0755 /etc/claude-code
# As in microbox-claude: no permission prompts and no sandbox of Claude Code's own, because
# the container is the boundary; no self-update and no other traffic than the model's. Root's,
# so the agent cannot change it.
COPY --chmod=0644 claude-managed-settings.json /etc/claude-code/managed-settings.json

FROM ${AGENT}
