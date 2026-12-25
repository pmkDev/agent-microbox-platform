# The forwarder image: distroless, non-root, no shell. It writes one file, to the directory
# in `--recorder-dir`, so it runs on a read-only root filesystem. Build from the repository root:
#
#   docker build -f crates/forwarder/Dockerfile -t amp-forwarder .
#
# It reads its configuration from /etc/forwarder/config.toml and takes the run id as an
# argument (`--run-id <id>`, added by the run's Job, as is `--recorder-dir <dir>`). Mount the configuration, the TLS
# certificate and key, and the projected service-account token read-only.

FROM docker.io/library/rust:1.97.0-slim-trixie@sha256:686a437ead83701e8f871e66e838c3ec55f46b5fc235b025756396ac823bdc51 AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
RUN cargo build --locked --release --package forwarder

# cc: glibc and libgcc for the binary, plus the CA certificates rustls trusts for an
# https PII service. No shell, no package manager.
FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
COPY --from=build /src/target/release/forwarder /usr/local/bin/forwarder
# The distroless nonroot user, numeric so Kubernetes can verify runAsNonRoot.
USER 65532:65532
EXPOSE 8443
ENTRYPOINT ["/usr/local/bin/forwarder", "--config", "/etc/forwarder/config.toml"]
