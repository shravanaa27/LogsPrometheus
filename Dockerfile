# All-in-one: log_generator + dummy_metrics_service + cognitive_verification_detector
# Exposes two metrics ports (8000, 8001). Prometheus must scrape both targets.
# The detector only calls out to Prometheus — set PROMETHEUS_BASE_URL for your network.

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY cognitive_verification_detector.py .
COPY log_generator.py .
COPY dummy_metrics_service/app.py ./dummy_metrics_service/app.py

COPY scripts/start_all.sh ./scripts/start_all.sh
RUN chmod +x ./scripts/start_all.sh

# Defaults suitable for Docker Desktop (Mac/Win). Linux may need:
#   docker run --add-host=host.docker.internal:host-gateway ...
ENV LOG_GENERATOR_METRICS_PORT=8000 \
    DUMMY_METRICS_PORT=8001 \
    PROMETHEUS_BASE_URL=http://host.docker.internal:9090/api/v1/query_range \
    LOG_LOG_GENERATOR_DIR=/app/logs/log_generator \
    LOG_DUMMY_METRICS_DIR=/app/logs/dummy_metrics

EXPOSE 8000 8001

# tini (installed above) reaps zombies and forwards signals to the shell
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/app/scripts/start_all.sh"]
