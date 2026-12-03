# syntax=docker/dockerfile:1
# Builds the Telegram WEB proxy relay (tproxy-server) from a pinned commit.
# Upstream ships no release artifacts, so we clone and build.

ARG TPROXY_REPOSITORY=https://github.com/telegramdesktop/tproxy-server.git
# Pinned: 2026-09-29 "Repair MTProxy permissions on existing installs too."
# (adds the secret-scan CPU DoS fix and optional base_path; empty base_path
# keeps the v1 capability, so existing links stay valid).
ARG TPROXY_REF=c8adb8b7c6b7fc46c12ae3acb68be9070c26a8e8

FROM golang:1.24-bookworm AS build
ARG TPROXY_REPOSITORY
ARG TPROXY_REF
WORKDIR /src
RUN set -eux; \
    git clone --filter=blob:none "${TPROXY_REPOSITORY}" .; \
    git checkout --detach "${TPROXY_REF}"; \
    go test ./...; \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/tproxy-server ./cmd/tproxy-server

FROM debian:12-slim
ARG TPROXY_REF
# The panel reads the running relay's version from this label.
LABEL org.amnezia.tproxy-ref="${TPROXY_REF}"
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*
COPY --from=build /out/tproxy-server /usr/local/bin/tproxy-server
WORKDIR /etc/tproxy
ENTRYPOINT ["/usr/local/bin/tproxy-server"]
CMD ["-config", "/etc/tproxy/config.json"]
