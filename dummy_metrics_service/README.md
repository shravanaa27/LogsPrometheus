# Dummy metrics generator

A small Python service that exposes **Prometheus** metrics on **`/metrics`** (default port **8000**). Values are noisy and include day/night cycles plus random CPU spikes, latency spikes, error bursts, and sudden drops in active users—useful for **PromQL**, **Grafana** dashboards, and **anomaly detection** experiments.

## Metrics

All metrics include a `service` label: `auth`, `payments`, or `orders`.

| Name | Type | Description |
|------|------|-------------|
| `app_cpu_usage_percent` | Gauge | CPU % (baseline ~20–60%, spikes 80–100%) |
| `app_memory_usage_mb` | Gauge | Memory MB (200–500) |
| `app_request_latency_ms` | Gauge | Latency in ms (50–200 typical, spikes 500–2000) |
| `app_active_users` | Gauge | Active users (50–200, day/night + occasional drops) |
| `app_requests_total` | Counter | Total requests (increases every 2s) |
| `app_errors_total` | Counter | Total errors (rare + burst events) |

Updates run every **2 seconds** (override with `UPDATE_INTERVAL_SEC`).

## Run locally

```bash
cd dummy_metrics_service
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open: [http://localhost:8000/metrics](http://localhost:8000/metrics)

### Log volume estimate (optional helper)

`app.py` sleeps a random interval between **`TICK_MIN`** and **`TICK_MAX`** seconds between log lines (per service). To see approximate logs/sec, logs/day, and disk use before tuning:

```bash
python estimate_log_volume.py
python estimate_log_volume.py --tick-min 0.01 --tick-max 0.1 --services 3
TICK_MIN=0.5 TICK_MAX=2.0 SERVICES=auth,payments,orders python estimate_log_volume.py
```

Uses **stdlib only** (no extra dependencies). Defaults match `app.py`.

### Port already in use (`Address already in use`)

Port **8000** is shared with `log_generator.py` and other tools. Only one process can listen on a port.

1. Stop the other app (Ctrl+C in its terminal), **or**
2. Run this service on another port:

```bash
METRICS_PORT=8001 python3 app.py
```

Then open [http://localhost:8001/metrics](http://localhost:8001/metrics) and point Prometheus at `host.docker.internal:8001` (or your chosen port).

On macOS you can see what holds the port: `lsof -i :8000`

### Environment variables (optional)

| Variable | Default | Meaning |
|----------|---------|---------|
| `METRICS_HOST` | `0.0.0.0` | Bind address |
| `METRICS_PORT` | `8000` | HTTP port |
| `UPDATE_INTERVAL_SEC` | `2.0` | Seconds between updates |
| `DAY_NIGHT_PERIOD_SEC` | `300` | Length of one full day/night sine cycle (seconds) |
| `P_CPU_SPIKE` | `0.05` | Probability of CPU spike per tick per service |
| `P_LATENCY_SPIKE` | `0.05` | Probability of latency spike |
| `P_ERROR_BURST` | `0.03` | Probability of starting an error burst |
| `P_ACTIVE_USERS_DROP` | `0.04` | Probability of active-user drop event |

## Build and run with Docker

From this directory:

```bash
docker build -t dummy-metrics:latest .
docker run --rm -p 8000:8000 dummy-metrics:latest
```

Metrics: [http://localhost:8000/metrics](http://localhost:8000/metrics)

## Add to Prometheus

Point your existing Prometheus at this process. Replace `<host>` with where Prometheus can reach the exporter.

**Prometheus on the same machine as the exporter:**

```yaml
scrape_configs:
  - job_name: "dummy-app"
    static_configs:
      - targets: ["localhost:8000"]
```

**Prometheus in Docker (Linux host):** use `host.docker.internal` on Docker Desktop (Mac/Windows) or the host LAN IP on Linux:

```yaml
scrape_configs:
  - job_name: "dummy-app"
    static_configs:
      - targets: ["host.docker.internal:8000"]
```

Reload or restart Prometheus after editing the config.

### Example PromQL

```promql
app_cpu_usage_percent
avg by (service) (app_active_users)
rate(app_requests_total[1m])
rate(app_errors_total[5m]) / rate(app_requests_total[5m])
```
