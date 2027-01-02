# The token refresher image: distroless, non-root, no shell. It runs on a read-only root
# filesystem and writes only the credential file, into a volume in memory. Build from the
# repository root:
#
#   docker build -f crates/token-refresher/Dockerfile -t amp-token-refresher .
#
# It reads its configuration from /etc/token-refresher/config.toml; mount it read-only.

FROM docker.io/library/rust:1.100.1-slim-trixie@sha256:ad7ede69a91f2774ba938f9beeb7971568f056854f269b7be7b27cfb4d72062e AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
RUN cargo build --locked --release --package token-refresher

# cc: glibc and libgcc for the binary, plus the CA certificates rustls trusts for Anthropic.
# No shell, no package manager.
FROM gcr.io/distroless/cc-debian13:nonroot@sha256:147226966a55b5d45e282d5c504872f2b0abcc2ef2a3a7eba44f8e175f872bdd
COPY --from=build /src/target/release/token-refresher /usr/local/bin/token-refresher
# The distroless nonroot user, numeric so Kubernetes can verify runAsNonRoot. The key proxy
# runs as the same one and can read the credential file, which has mode 0600.
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/token-refresher", "--config", "/etc/token-refresher/config.toml"]
