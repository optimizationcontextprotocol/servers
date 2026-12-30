# syntax=docker/dockerfile:1.7
# One reference server as an HTTP remote (the HTTP binding), for a deployment that runs it next to a registry.
#
# Every package, the SDK included, is installed at the version in the server's uv.lock. From this folder:
#   docker build --build-arg SERVER=routing-vehicles -t ocp-server-routing-vehicles .
#   docker run --network host ocp-server-routing-vehicles                    # http://127.0.0.1:8000
#   docker run --network host -e MCP_PORT=8001 ocp-server-routing-vehicles   # and MCP at http://127.0.0.1:8001/mcp
#
# The HTTP binding listens on 127.0.0.1 only and accepts only Host 127.0.0.1:<port> or localhost:<port> and no
# Origin: a reverse proxy in the same network namespace publishes it, rewriting Host and dropping Origin.
# With MCP_PORT set, the same process also serves MCP over Streamable HTTP on 127.0.0.1:$MCP_PORT at /mcp. It accepts
# a loopback Host, or MCP_ALLOWED_HOST (the public name, when the proxy keeps Host), and no Origin unless
# MCP_ALLOWED_ORIGIN names it. A proxy publishing it at a path prefix strips the prefix.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.9.25 AS uv

FROM ${PYTHON_IMAGE} AS build
ARG SERVER
COPY --from=uv /uv /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
COPY src/${SERVER} /build/${SERVER}
WORKDIR /build/${SERVER}
RUN --mount=type=cache,target=/root/.cache/uv test -n "${SERVER}" \
    && uv sync --locked --no-dev --no-editable \
    && /app/.venv/bin/python -c "import ocp_sdk.mcp_binding"

FROM ${PYTHON_IMAGE}
ARG SERVER
ARG SOURCE_COMMIT=unknown
LABEL org.opencontainers.image.title="ocp-server-${SERVER}" org.opencontainers.image.revision="${SOURCE_COMMIT}"
RUN useradd --system --uid 10001 --create-home --home-dir /home/server server
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 SERVER=${SERVER} PORT=8000
USER 10001
WORKDIR /home/server
CMD ["sh", "-c", "exec ocp-server-$SERVER --http $PORT ${MCP_PORT:+--mcp-http $MCP_PORT} ${MCP_ALLOWED_HOST:+--mcp-allowed-host $MCP_ALLOWED_HOST} ${MCP_ALLOWED_ORIGIN:+--mcp-allowed-origin $MCP_ALLOWED_ORIGIN}"]
