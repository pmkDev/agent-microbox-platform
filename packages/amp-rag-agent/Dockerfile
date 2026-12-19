# The RAG agent image: answers questions about the corpus, through the PII service.
# Python on Debian slim, non-root, no bytecode written at run time, so it runs on a
# read-only root filesystem (mount an emptyDir at /tmp). Build from the repository root:
#
#   docker build -f packages/amp-rag-agent/Dockerfile -t amp-rag-agent .
#
# Its arguments come from the chart (the PII service, the token file); the pgvector DSN
# comes from the environment (AMP_RAG_PGVECTOR_DSN).

FROM docker.io/astral/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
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
RUN uv sync --locked --no-dev --no-editable --package amp-rag-agent

FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
COPY --from=build /opt/amp/venv /opt/amp/venv
ENV PATH=/opt/amp/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp
# Numeric, so Kubernetes can verify runAsNonRoot; the same UID as the Rust images.
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/opt/amp/venv/bin/amp-rag-agent"]
