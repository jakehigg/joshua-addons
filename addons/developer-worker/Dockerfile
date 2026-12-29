# syntax=docker/dockerfile:1

# The developer worker. The developer manager starts one container of this
# image for each task. No person runs it by hand.

# Build stage: resolve and install the member and its dependencies.
FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app
COPY . /app
RUN uv sync --frozen --no-dev --package joshua-developer-worker

# Runtime stage: git, Node, the npm Claude Code CLI, the validators, the venv,
# and the package.
FROM python:3.13-slim AS runtime

# git clones, commits, and pushes the task branch.
#
# The session normally does not run the npm CLI. claude-agent-sdk starts the
# CLI that its wheel bundles (2.1.280 at SDK 0.2.158), and looks on PATH only
# when that file is missing. The npm CLI, at the version of the bundled CLI,
# is that fallback. Node stays for two reasons: the npm CLI needs it, and the
# model runs the formatter and the tests of a JavaScript project with Bash.
#
# The CLI needs Node 22 or newer, and Debian's nodejs is 20.x, so Node comes
# from NodeSource. npm 11 blocks install scripts by default; the CLI's
# postinstall links the platform binary, so --allow-scripts permits that one
# package. "claude --version" proves the fallback works.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    git \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g npm@11.18.0 \
    && npm install -g --allow-scripts=@anthropic-ai/claude-code @anthropic-ai/claude-code@2.1.280 \
    && claude --version

# The validators of a run: pytest, yamllint, helm, kustomize, and
# kubeconform. A task reaches the manager and the git tunnel only, so a tool
# that is not in the image is not available: there is no "pip install" and no
# "helm repo add" at run time, and no package cache. Each version is pinned,
# and each command prints its version, so a build fails on a tool that is
# missing. "The validators in the image" in README.md lists them.
#
# pytest and yamllint go in a venv of their own, so they stay out of the
# worker venv and out of the venv of a project. TARGETARCH is amd64 or arm64,
# the two architectures of the release, and it is the name that each download
# uses.
ARG TARGETARCH
ARG PYTEST_VERSION=9.1.1
ARG YAMLLINT_VERSION=1.38.0
ARG HELM_VERSION=3.16.3
ARG KUSTOMIZE_VERSION=5.5.0
ARG KUBECONFORM_VERSION=0.6.7
RUN python -m venv /opt/validators \
    && /opt/validators/bin/pip install --no-cache-dir \
        "pytest==${PYTEST_VERSION}" "yamllint==${YAMLLINT_VERSION}" \
    && ln -s /opt/validators/bin/pytest /usr/local/bin/pytest \
    && ln -s /opt/validators/bin/yamllint /usr/local/bin/yamllint \
    && curl -fsSL "https://get.helm.sh/helm-v${HELM_VERSION}-linux-${TARGETARCH}.tar.gz" \
        | tar -xz -C /tmp "linux-${TARGETARCH}/helm" \
    && mv "/tmp/linux-${TARGETARCH}/helm" /usr/local/bin/helm \
    && rm -rf "/tmp/linux-${TARGETARCH}" \
    && curl -fsSL "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv${KUSTOMIZE_VERSION}/kustomize_v${KUSTOMIZE_VERSION}_linux_${TARGETARCH}.tar.gz" \
        | tar -xz -C /usr/local/bin kustomize \
    && curl -fsSL "https://github.com/yannh/kubeconform/releases/download/v${KUBECONFORM_VERSION}/kubeconform-linux-${TARGETARCH}.tar.gz" \
        | tar -xz -C /usr/local/bin kubeconform \
    && pytest --version \
    && yamllint --version \
    && helm version --short \
    && kustomize version \
    && kubeconform -v

# kubeconform downloads a schema for each resource by default, and a task
# cannot. The schemas of one Kubernetes version are in the image, and
# KUBECONFORM_SCHEMAS names their folder for the -schema-location flag (see
# README.md).
ARG KUBERNETES_SCHEMA_VERSION=1.31.0
ENV KUBECONFORM_SCHEMAS=/opt/kubeconform/schemas
RUN git clone --depth 1 --filter=blob:none --no-checkout \
        https://github.com/yannh/kubernetes-json-schema /tmp/schemas \
    && git -C /tmp/schemas sparse-checkout set --no-cone \
        "v${KUBERNETES_SCHEMA_VERSION}-standalone-strict" \
    && git -C /tmp/schemas checkout \
    && mkdir -p /opt/kubeconform \
    && mv "/tmp/schemas/v${KUBERNETES_SCHEMA_VERSION}-standalone-strict" "${KUBECONFORM_SCHEMAS}" \
    && rm -rf /tmp/schemas \
    && test -f "${KUBECONFORM_SCHEMAS}/deployment-apps-v1.json"

RUN useradd --uid 1000 --create-home worker \
    && mkdir -p /work/home/.claude \
    && chown -R 1000:1000 /work
COPY --from=builder --chown=1000:1000 /app/.venv /app/.venv
COPY --from=builder --chown=1000:1000 /app/addons/developer-worker /app/addons/developer-worker
WORKDIR /work
ENV PATH="/app/.venv/bin:$PATH" \
    HOME=/work/home \
    CLAUDE_CONFIG_DIR=/work/home/.claude
USER 1000
ENTRYPOINT ["python", "-m", "joshua_developer_worker"]
