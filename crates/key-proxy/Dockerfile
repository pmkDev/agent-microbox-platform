# The key proxy image: distroless, non-root, no shell, nothing written to disk, so it runs
# on a read-only root filesystem. Build from the repository root:
#
#   docker build -f crates/key-proxy/Dockerfile -t amp-key-proxy .
#
# It reads its configuration from /etc/key-proxy/config.toml and the credential from the
# file that configuration names; mount both read-only.

FROM docker.io/library/rust:1.100.1-slim-trixie@sha256:ad7ede69a91f2774ba938f9beeb7971568f056854f269b7be7b27cfb4d72062e AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
RUN cargo build --locked --release --package key-proxy

# cc: glibc and libgcc for the binary, plus the CA certificates rustls trusts for an
# https upstream. No shell, no package manager.
FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
COPY --from=build /src/target/release/key-proxy /usr/local/bin/key-proxy
# The distroless nonroot user, numeric so Kubernetes can verify runAsNonRoot.
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/key-proxy", "--config", "/etc/key-proxy/config.toml"]
