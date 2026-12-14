FROM python:3.14-slim

ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libopencore-amrnb0 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /app/requirements.txt
COPY tools/integration-probe/requirements-fixtures.txt /app/requirements-fixtures.txt
RUN python -m pip install --no-cache-dir -r requirements.txt -r requirements-fixtures.txt
COPY src/ /app/src/
COPY tools/integration-probe/probe.example.toml /app/probe.example.toml
RUN mkdir -p /app/runtime/integration-probe && chown -R 10001:10001 /app/runtime

USER 10001:10001
EXPOSE 8760
ENTRYPOINT ["python", "-m", "integration_probe"]
