# The image each run's container starts from (lite mode, ADR-0003). It holds what the
# scripted agents and a coding task need (sh, git, curl, python3) and runs the agent as
# a non-root user. No package is installed at build time: buildpack-deps' scm variant
# already has git, curl, ca-certificates and python3, so the image is exactly the pinned
# base plus the lines below.
#
# HTTPS from the container is intercepted and re-signed with the Cloudflare Containers CA,
# which the runtime mounts at /etc/cloudflare/certs/cloudflare-containers-ca.crt when the
# container starts. The link below puts it into the system trust store as soon as
# amp-sandbox-prepare runs update-ca-certificates, before the agent's first command.
FROM docker.io/library/buildpack-deps:trixie-scm@sha256:23479f0336f9f8dca3bc45bb0d5ad61c47993892cc31248455e08f43117fb682

# The agent: UID 10001, its own group, no sudo. The Worker runs every agent command as it.
RUN useradd --uid 10001 --user-group --create-home --shell /bin/sh agent \
    && ln -s /etc/cloudflare/certs/cloudflare-containers-ca.crt \
        /usr/local/share/ca-certificates/cloudflare-containers-ca.crt \
    && install -d -m 0755 -o agent -g agent /workspace \
    && install -d -m 0700 -o root -g root /opt/amp
COPY --chmod=0755 amp-sandbox-prepare amp-sandbox-diff /usr/local/bin/
WORKDIR /workspace
CMD ["sleep", "infinity"]
