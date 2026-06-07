# Quantar Fleet Slack app (Bolt, Socket Mode).
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
COPY README.md /app/README.md
COPY quantar_slack /app/quantar_slack

RUN pip install --no-cache-dir .

# The verb allowlist is loaded read-only for confirm/role rendering. compose
# mounts ../catalog -> /catalog read-only; point the app there.
ENV QUANTAR_SLACK_VERBS_YAML_PATH=/catalog/verbs.yaml

# Drop privileges.
RUN useradd --system --uid 10002 quantar
USER quantar

# Socket Mode is outbound-only; no port to expose.
CMD ["quantar-slack"]
