# Quantar Fleet cloud backend.
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install the package first (better layer caching). asyncpg needs no build deps
# on the slim image for the manylinux wheel; keep the image lean.
COPY pyproject.toml /app/pyproject.toml
COPY app /app/app
COPY config /app/config

RUN pip install --no-cache-dir .

# The verb allowlist lives in the repo at ../../catalog/verbs.yaml. In the
# container we expect it mounted (or copied) to /catalog/verbs.yaml; point the
# settings there. docker-compose mounts ../../catalog -> /catalog read-only.
ENV QF_VERBS_PATH=/catalog/verbs.yaml \
    QF_ACTORS_PATH=/app/config/actors.yaml \
    QF_THRESHOLDS_PATH=/app/config/thresholds.yaml

# Drop privileges.
RUN useradd --system --uid 10001 quantar
USER quantar

EXPOSE 8000

# uvicorn serves the FastAPI app. The app object does not connect at import; the
# lifespan opens the DB pool + MQTT loop when the server starts.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
