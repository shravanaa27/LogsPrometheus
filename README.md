# Cognitive Verification Anomaly Detector

This project contains a Python-based anomaly detector for Prometheus metrics. It applies statistical checks and a "cognitive verification" layer so that isolated noise is down-ranked while correlated symptoms are treated as suspicious or confirmed anomalies.

The detector reads Prometheus time-series data from the HTTP API, evaluates recent behavior against a local baseline, and logs JSON results continuously every 30 seconds.

## Features

- Fetches data from the Prometheus `query_range` API
- Detects anomalies using:
  - moving-average drift
  - z-score deviation
  - sudden spike comparison
- Performs multi-signal correlation before declaring anomalies
- Produces an anomaly score from `0.0` to `1.0`
- Explains why a result was triggered in plain English
- Supports:
  - short-term and long-term analysis windows
  - configurable thresholds via environment variables
  - memory leak trend detection
  - traffic burst detection

## Metrics Expected

The script is designed to work with these metrics:

- `app_cpu_usage_percent` (Gauge)
- `app_memory_usage_mb` (Gauge)
- `app_requests_total` (Counter)
- `app_errors_total` (Counter)
- `app_request_latency_seconds` (Histogram)

Note: the default PromQL for latency uses histogram buckets, so Prometheus must expose `app_request_latency_seconds_bucket`.

## Files

- `cognitive_verification_detector.py`: main detector script
- `log_generator.py`: multi-instance metrics + JSON logs
- `dummy_metrics_service/app.py`: multi-service labeled metrics + JSON logs
- `scripts/start_all.sh`: starts all three apps in one process group (used by root `Dockerfile`)
- `Dockerfile`: **all-in-one** image — log generator + dummy metrics + detector (see `DOCKER.md`)
- `docker-compose.yml`: Prometheus (custom build) + Grafana
- `Dockerfile.prometheus`: copies `prometheus.yml` into the Prometheus image
- `prometheus.yml`: Prometheus scrape configuration
- `query.md`: example PromQL queries for validation
- `DOCKER.md`: build/run the all-in-one container and Prometheus scrape examples

### All-in-one Docker (metrics + detector)

To run **log_generator**, **dummy_metrics_service**, and **cognitive_verification_detector** in a **single container** (two metrics ports: 8000 and 8001), see **`DOCKER.md`**.

## Requirements

- Python 3.10+
- Prometheus reachable at `http://localhost:9090`
- The application metrics must be exposed and scraped by Prometheus

Python packages:

```bash
pip install requests pandas numpy
```

## How It Works

The detector compares a recent short window against an earlier local baseline:

- short window: last `5m`
- long window: last `15m`
- polling interval: every `30s`

It then evaluates:

- CPU anomalies
- latency anomalies
- error-rate anomalies
- memory anomalies
- traffic burst anomalies
- memory leak trends

Finally, it performs cognitive verification:

- high CPU alone: down-ranked
- high CPU + high latency: suspicious
- high CPU + high latency + high error rate: confirmed anomaly

Example output:

```json
{
  "anomaly": true,
  "score": 0.84,
  "reason": "CPU is 2.3σ above baseline, latency increased by 180%, error rate doubled. CPU, latency, and error rate all moved together, so this is treated as a confirmed anomaly.",
  "triggered_signals": [
    "cpu",
    "latency",
    "error_rate"
  ]
}
```

## Run The Detector Locally

If Prometheus is already running on `localhost:9090`, you can run the detector directly:

```bash
python3 cognitive_verification_detector.py
```

If Prometheus is running somewhere else:

```bash
PROMETHEUS_BASE_URL="http://your-prometheus:9090/api/v1/query_range" python3 cognitive_verification_detector.py
```

## Docker Setup For Prometheus And Grafana

The detector itself runs as a normal Python script. Prometheus and Grafana can be started in Docker using the configuration below.

Prometheus is built from `Dockerfile.prometheus`, which **copies** `prometheus.yml` into the image. That avoids bind-mounting from folders like **Desktop** on macOS, where Docker Desktop can return `operation not permitted` when opening the mounted file.

After you change `prometheus.yml`, rebuild Prometheus:

```bash
docker compose build prometheus --no-cache
docker compose up -d
```

### 1. `docker-compose.yml` (in this repo)

The repo includes `docker-compose.yml` with:

- **Prometheus**: built from `Dockerfile.prometheus` (config baked in)
- **Grafana**: `grafana/grafana:latest` on port `3000`

Start with:

```bash
docker compose up -d --build
```

### 2. Create `prometheus.yml`

Replace the scrape target with the address where your application exposes Prometheus metrics.

On macOS, if your app is running on the host machine, `host.docker.internal` is usually the easiest option.

```yaml
global:
  scrape_interval: 15s

scrape_configs:
  - job_name: "app"
    metrics_path: /metrics
    static_configs:
      - targets:
          - "host.docker.internal:8000"
```

If your app exposes metrics on a different port or path, update `targets` and `metrics_path`, then rebuild Prometheus (config is baked into the image):

```bash
docker compose build prometheus --no-cache
docker compose up -d
```

### 3. Start Prometheus And Grafana

```bash
docker compose up -d --build
```

### 4. Verify Prometheus

Open:

- Prometheus: [http://localhost:9090](http://localhost:9090)
- Grafana: [http://localhost:3000](http://localhost:3000)

You can also verify metrics with:

```bash
curl "http://localhost:9090/api/v1/query?query=up"
```

### 5. Add Prometheus As A Grafana Data Source

In Grafana:

1. Sign in with `admin` / `admin`
2. Go to `Connections` -> `Data sources`
3. Add a Prometheus data source
4. Use the URL:

```text
http://prometheus:9090
```

If you are configuring Grafana from outside Docker rather than from the Grafana container context, use:

```text
http://localhost:9090
```

## Running The Full Stack

Start Docker services first:

```bash
docker compose up -d --build
```

Then run the detector:

```bash
python3 cognitive_verification_detector.py
```

The expected order is:

1. your app exposes `/metrics`
2. Prometheus scrapes the app
3. Grafana visualizes Prometheus
4. the Python detector queries Prometheus and logs anomaly decisions

## Environment Variables

### Prometheus Connection

- `PROMETHEUS_BASE_URL` default: `http://localhost:9090/api/v1/query_range`
- `PROMETHEUS_TIMEOUT_SECONDS` default: `10`
- `PROMETHEUS_STEP` default: `30s`

### Analysis Windows

- `SHORT_WINDOW` default: `5m`
- `LONG_WINDOW` default: `15m`
- `POLL_INTERVAL_SECONDS` default: `30`

### Global Scoring

- `ANOMALY_SCORE_THRESHOLD` default: `0.65`

### Per-Signal Thresholds

- `CPU_ZSCORE_THRESHOLD`
- `CPU_SPIKE_RATIO_THRESHOLD`
- `CPU_MOVING_RATIO_THRESHOLD`
- `CPU_MIN_ABSOLUTE`
- `LATENCY_ZSCORE_THRESHOLD`
- `LATENCY_SPIKE_RATIO_THRESHOLD`
- `LATENCY_MOVING_RATIO_THRESHOLD`
- `LATENCY_MIN_ABSOLUTE`
- `ERROR_RATE_ZSCORE_THRESHOLD`
- `ERROR_RATE_SPIKE_RATIO_THRESHOLD`
- `ERROR_RATE_MOVING_RATIO_THRESHOLD`
- `ERROR_RATE_MIN_ABSOLUTE`
- `MEMORY_ZSCORE_THRESHOLD`
- `MEMORY_SPIKE_RATIO_THRESHOLD`
- `MEMORY_MOVING_RATIO_THRESHOLD`
- `MEMORY_MIN_ABSOLUTE`
- `TRAFFIC_ZSCORE_THRESHOLD`
- `TRAFFIC_SPIKE_RATIO_THRESHOLD`
- `TRAFFIC_MOVING_RATIO_THRESHOLD`
- `TRAFFIC_MIN_ABSOLUTE`

### Memory Leak Thresholds

- `MEMORY_LEAK_SLOPE_MB_PER_MINUTE`
- `MEMORY_LEAK_MONOTONICITY_THRESHOLD`
- `MEMORY_LEAK_R2_THRESHOLD`

### PromQL Overrides

You can replace the default queries with environment variables:

- `QUERY_CPU`
- `QUERY_MEMORY`
- `QUERY_REQUEST_RATE`
- `QUERY_ERROR_RATE`
- `QUERY_LATENCY`

Example:

```bash
QUERY_LATENCY='histogram_quantile(0.99, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))' \
python3 cognitive_verification_detector.py
```

## Troubleshooting

### Prometheus Restarts With `operation not permitted` (macOS)

If logs show `open /etc/prometheus/prometheus.yml: operation not permitted`, Docker Desktop often cannot read a bind-mounted file from **Desktop** (or similar paths). This repo avoids that by baking `prometheus.yml` into the image via `Dockerfile.prometheus`.

Use:

```bash
docker compose down
docker compose up -d --build
```

### Prometheus Is Running But The Detector Fails

Check:

- Prometheus is reachable on `localhost:9090`
- your metrics exist in Prometheus
- the latency histogram bucket metric exists
- the scrape target is healthy in Prometheus `Status -> Targets`

### No Data Is Returned

Run example queries in Prometheus:

```promql
avg(app_cpu_usage_percent)
avg(app_memory_usage_mb)
sum(rate(app_requests_total[1m]))
sum(rate(app_errors_total[1m])) / clamp_min(sum(rate(app_requests_total[1m])), 0.001)
histogram_quantile(0.95, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))
```

### Grafana Cannot Reach Prometheus

If both run in the same Docker Compose stack, use:

```text
http://prometheus:9090
```

If you are opening Grafana locally and testing manually from your host, use:

```text
http://localhost:9090
```

## Notes

- Prometheus must be running before the detector can fetch data
- Grafana is optional for the detector, but useful for dashboards and investigation
- The detector currently logs JSON to stdout, which makes it easy to send into a file, log pipeline, or process supervisor
