# Single image: Python control plane + Node 22 Claude Agent SDK worker + gws / az CLIs.
# Build from the repo root:  docker build -f deploy/docker/Dockerfile -t devtwin:dev .
#   --build-arg INSTALL_AZ=0   skips the Azure CLI (~1 GB) for local/e2e images.
FROM node:22-trixie-slim AS node

FROM python:3.12-slim-trixie
ARG INSTALL_AZ=1
ARG GWS_VERSION=0.22.5
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 UV_COMPILE_BYTECODE=1 \
    DEVTWIN_WORKER_CMD="node /app/worker/src/index.mjs" DEVTWIN_WORKSPACE=/workspace

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# git for worktrees. bubblewrap and socat because Claude Code requires them for
# CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1 (bwrap wraps each Bash command, socat bridges its network), which
# keeps the OAuth token out of the engineer's tool subprocesses. Claude Code's own Bash sandbox
# stays disabled (builtinSandbox=false): isolation comes from the container / gVisor sandbox pod, and the
# 0-byte mount-point files bwrap can leave in the checkout are removed by worktree.py.
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl bubblewrap socat \
 && if [ "$INSTALL_AZ" = "1" ]; then curl -sL https://aka.ms/InstallAzureCLIDeb | bash \
      && az extension add --name azure-devops --yes; fi \
 && rm -rf /var/lib/apt/lists/*
RUN npm install -g "@googleworkspace/cli@${GWS_VERSION}" && gws --version

RUN useradd -m -u 10001 devtwin
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev && chown -R devtwin /app
COPY worker/package.json worker/package-lock.json ./worker/
RUN cd worker && npm ci --omit=dev
COPY worker/src ./worker/src
COPY AGENTS.md /app/AGENTS.md

USER devtwin
ENV PATH="/app/.venv/bin:$PATH" HOME=/home/devtwin
EXPOSE 8080
CMD ["devtwin", "serve"]
