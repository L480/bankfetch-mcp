# syntax=docker/dockerfile:1.7

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS sc
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl minisign \
    && rm -rf /var/lib/apt/lists/*
ARG SC_VERSION=v1.3.0
ARG TARGETARCH
# Public release signing key of Scalable Capital (public-docs/verify-releases.md).
ARG SC_MINISIGN_KEY=RWRKuuSASIzbSYpuU5gdXeTkXirJBl5+XVXLP6E60hBUUKZ5HPIGjV8b
WORKDIR /dl
RUN case "${TARGETARCH:-amd64}" in \
        amd64) arch=x86_64 ;; \
        arm64) arch=aarch64 ;; \
        *) echo "unsupported arch ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && base="https://github.com/ScalableCapital/scalable-cli/releases/download/${SC_VERSION}" \
    && asset="sc-${SC_VERSION}-linux-${arch}-gnu.tar.gz" \
    && sums="sc-${SC_VERSION}-SHA256SUMS" \
    && for f in "${asset}" "${sums}" "${sums}.minisig"; do \
        curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
            --output "${f}" "${base}/${f}"; \
    done \
    && minisign -V -P "${SC_MINISIGN_KEY}" -m "${sums}" -x "${sums}.minisig" \
    && grep -F "  ${asset}" "${sums}" | sha256sum -c - \
    && mkdir out \
    && tar -xzf "${asset}" -C out \
    && install -D -m 0755 "$(find out -type f -name sc | head -n 1)" /out/sc \
    && /out/sc --version

FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.23@sha256:61d393e44e249f2e4b526b6c7ddcecce245946826e608e11c93ad4f5bba55b21 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project
COPY . .
ARG VERSION=0.0.0
RUN --mount=type=cache,target=/root/.cache/uv \
    uv version --frozen "${VERSION}" \
    && uv sync --frozen --no-dev --no-editable

FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
# The upstream python image lags Debian security updates; pull them in at build time.
# hadolint ignore=DL3005
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 2416 bankfetch \
    && useradd --system --uid 2416 --gid 2416 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin bankfetch \
    && install -d -m 0700 -o 2416 -g 2416 /config /data
COPY --from=sc /out/sc /usr/local/bin/sc
COPY --from=build /app/.venv /app/.venv
# pip is not needed at runtime and its vendored libraries only trigger CVE findings.
RUN rm -rf /usr/local/lib/python3.*/site-packages/pip* \
    /usr/local/bin/pip* \
    /usr/local/lib/python3.*/ensurepip/_bundled
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BANKFETCH_CONFIG=/config/config.enc \
    BANKFETCH_OUTPUT_DIR=/data
USER 2416:2416
EXPOSE 8000
VOLUME ["/config", "/data"]
ENTRYPOINT ["bankfetch"]
CMD ["--help"]
