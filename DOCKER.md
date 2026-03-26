# All-in-one Docker image

One container runs three processes:

| Process | Role | Port |
|---------|------|------|
| `log_generator.py` | Metrics + JSON logs (`instance-*`) | **8000** `/metrics` |
| `dummy_metrics_service/app.py` | Metrics + JSON logs (`service=auth|…`) | **8001** `/metrics` |
| `cognitive_verification_detector.py` | Reads Prometheus API, logs anomalies to stdout | *(none)* |

Prometheus is **not** included — run your existing Prometheus separately and scrape both exporter ports.

## Build

From the repository root:

```bash
docker build -t logs-prometheus-stack:latest .
```

## Run

Map **both** metrics ports. Point the detector at your Prometheus URL (from inside the container).

**Docker Desktop (Mac / Windows)** — `host.docker.internal` works:

```bash
docker run --rm \
  -p 8000:8000 -p 8001:8001 \
  -e PROMETHEUS_BASE_URL=http://host.docker.internal:9090/api/v1/query_range \
  logs-prometheus-stack:latest
```

**Linux** — add the host gateway so `host.docker.internal` resolves:

```bash
docker run --rm \
  --add-host=host.docker.internal:host-gateway \
  -p 8000:8000 -p 8001:8001 \
  -e PROMETHEUS_BASE_URL=http://host.docker.internal:9090/api/v1/query_range \
  logs-prometheus-stack:latest
```

If Prometheus runs in another Docker network, use that service URL instead, for example:

```bash
-e PROMETHEUS_BASE_URL=http://prometheus:9090/api/v1/query_range
```

(Use `--network` so the container can reach `prometheus`.)

## Prometheus scrape configuration

Scrape **both** targets so the detector sees the same metric names from both simulators (different labels):

```yaml
scrape_configs:
  - job_name: "log-generator"
    metrics_path: /metrics
    static_configs:
      - targets: ["host.docker.internal:8000"]

  - job_name: "dummy-metrics"
    metrics_path: /metrics
    static_configs:
      - targets: ["host.docker.internal:8001"]
```

If Prometheus runs on the host and the exporters run in Docker with published ports, use `localhost:8000` and `localhost:8001` instead.

## Environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `LOG_GENERATOR_METRICS_PORT` | `8000` | `log_generator.py` listen port |
| `DUMMY_METRICS_PORT` | `8001` | `dummy_metrics_service` listen port |
| `PROMETHEUS_BASE_URL` | `http://host.docker.internal:9090/api/v1/query_range` | Detector `query_range` endpoint |
| `LOG_LOG_GENERATOR_DIR` | `/app/logs/log_generator` | JSON logs from log generator |
| `LOG_DUMMY_METRICS_DIR` | `/app/logs/dummy_metrics` | JSON logs from dummy metrics |
| `METRICS_HOST` | `0.0.0.0` | Bind address for both exporters |

## Logs inside the container

- Application JSON logs: `/app/logs/log_generator/`, `/app/logs/dummy_metrics/`
- Anomaly output: detector writes to **stdout** (`docker logs`)

To persist JSON logs on the host:

```bash
docker run ... \
  -v "$(pwd)/container-logs/log_generator:/app/logs/log_generator" \
  -v "$(pwd)/container-logs/dummy_metrics:/app/logs/dummy_metrics" \
  logs-prometheus-stack:latest
```
