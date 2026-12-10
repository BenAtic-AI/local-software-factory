# syntax=docker/dockerfile:1

FROM node:24-bookworm-slim AS frontend-build

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM node:24-bookworm-slim AS copilot-cli

# Preserve npm's executable links and the complete platform-specific dependency
# tree, including native optional packages and install-script results.
RUN npm install --global --no-audit --no-fund @github/copilot@1.0.105 \
    && mkdir -p /opt/node-runtime/bin /opt/node-runtime/lib \
    && cp -a /usr/local/bin/node /usr/local/bin/npm /usr/local/bin/npx \
        /usr/local/bin/copilot /opt/node-runtime/bin/ \
    && cp -a /usr/local/lib/node_modules /opt/node-runtime/lib/

FROM mcr.microsoft.com/dotnet/sdk:10.0.403-noble

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYDANTIC_AI_NO_BANNER=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_CLI_UI_LANGUAGE=en-US \
    DOTNET_CLI_HOME=/home/factory \
    FACTORY_DATA_DIR=/data \
    FACTORY_CODEX_HOME=/home/factory/.factory-codex \
    COPILOT_HOME=/home/factory/.copilot \
    COPILOT_CLI_EXTRACT_DIR=/opt/copilot-runtime

# Both stages use glibc on the same target architecture. Noble supplies a newer
# glibc than Bookworm; retain Node's libatomic and C++ runtime dependencies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-venv git ca-certificates libatomic1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 factory \
    && useradd --uid 10001 --gid factory --create-home --shell /bin/bash factory \
    && install -d -o factory -g factory -m 0700 \
        /data /home/factory/.copilot /home/factory/.factory-codex /opt/copilot-runtime \
    && python3 -m venv /opt/venv

COPY --from=copilot-cli /opt/node-runtime/ /usr/local/

WORKDIR /opt/factory
COPY pyproject.toml requirements.lock ./
RUN python -m pip install --no-cache-dir -r requirements.lock
COPY src/ ./src/
COPY --from=frontend-build /build/src/local_factory/static/ ./src/local_factory/static/
RUN python -m pip install --no-cache-dir --no-deps . \
    && python -m copilot download-runtime \
    && chown -R factory:factory /opt/copilot-runtime

USER 10001:10001
WORKDIR /data

# Fail the build if a copied binary, shared library, CLI link, or entry point is
# unusable. These checks require no account or model request.
RUN dotnet --version \
    && node --version \
    && npm --version \
    && copilot --version \
    && python -c "from codex_cli_bin import bundled_codex_path; import subprocess; subprocess.run([str(bundled_codex_path()), '--version'], check=True)" \
    && factory --help > /dev/null \
    && python -c "from importlib.resources import files; p = files('local_factory') / 'static'; assert (p / 'index.html').is_file(); assert any((p / 'assets').iterdir())"

EXPOSE 8080
CMD ["factory", "serve", "--host", "0.0.0.0", "--port", "8080"]
