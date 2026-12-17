FROM python:3.13-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# Independent API target. No worker tools or Docker client.
FROM base AS backend
COPY backend/requirements.txt /tmp/requirements.txt
RUN sed '/^# Endpoint tests/,$d' /tmp/requirements.txt > /tmp/runtime.txt \
    && python -m pip install --no-cache-dir -r /tmp/runtime.txt \
    && python -m pip check
COPY shared/ shared/
COPY backend/app/ backend/app/
COPY backend/__init__.py backend/main.py backend/
USER 10001:10001
CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS worker
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY worker/requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt && python -m pip check
COPY shared/ shared/
COPY worker/__init__.py worker/main.py worker/watchdog.py worker/
COPY worker/jobs/ worker/jobs/
COPY worker/sandbox/ worker/sandbox/
CMD ["python", "-m", "worker.main"]
