# The PII service image, with the pinned spaCy models installed at build.
# Python on Debian slim, non-root, no bytecode written at run time, so it runs on a
# read-only root filesystem (mount an emptyDir at /tmp). Build from the repository root:
#
#   docker build -f packages/amp-pii-service/Dockerfile -t amp-pii-service .
#
# Its arguments come from the chart (upstream, callers, Redis); the models are in
# /opt/amp/spacy-models, the service's default --models-dir.

FROM docker.io/astral/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

# Python base, both stages: the 2026-12-19 build, pinned 2026-12-20, younger than 3 days
# because it fixes the T2 image scan's HIGH findings (AGENTS.md, Pins): openssl
# 3.5.10-1~deb13u1, libc6 2.41-12+deb13u6, passwd 1:4.17.5-0+deb13u1. The commit
# that pinned it names the CVEs.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS build
COPY --from=uv /uv /usr/local/bin/uv
# The workspace's locked dependencies of this one package, not editable, bytecode compiled
# now; uv uses the image's Python and downloads none.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/amp/venv
WORKDIR /src
COPY pyproject.toml uv.lock .python-version ./
COPY packages ./packages
RUN uv sync --locked --no-dev --no-editable --package amp-pii-service
# The pinned spaCy models (src/amp_pii_service/spacy-models.env), each wheel checked
# against its SHA-256. The service itself never downloads anything.
RUN /opt/amp/venv/bin/amp-pii-models install /opt/amp/spacy-models

FROM docker.io/library/python:3.13.18-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
COPY --from=build /opt/amp/venv /opt/amp/venv
COPY --from=build /opt/amp/spacy-models /opt/amp/spacy-models
ENV PATH=/opt/amp/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp
# Numeric, so Kubernetes can verify runAsNonRoot; the same UID as the Rust images.
USER 65532:65532
EXPOSE 8080 9090
ENTRYPOINT ["/opt/amp/venv/bin/amp-pii-service"]
