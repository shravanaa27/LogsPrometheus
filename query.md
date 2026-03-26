# Prometheus Queries

Use these PromQL queries in Prometheus or Grafana to verify that your application metrics are being scraped correctly.

## 1. CPU Usage

```promql
avg(app_cpu_usage_percent)
```

Checks the current average CPU usage percent reported by the application.

## 2. Memory Usage

```promql
avg(app_memory_usage_mb)
```

Checks the current average memory usage in MB.

## 3. Request Rate

```promql
sum(rate(app_requests_total[1m]))
```

Shows the per-second request throughput over the last minute.

## 4. Error Rate Ratio

```promql
sum(rate(app_errors_total[1m])) / clamp_min(sum(rate(app_requests_total[1m])), 0.001)
```

Shows the fraction of requests that are failing.

## 5. Error Throughput

```promql
sum(rate(app_errors_total[1m]))
```

Shows the per-second application error throughput.

## 6. P95 Latency

```promql
histogram_quantile(0.95, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))
```

Shows the 95th percentile request latency over the last 5 minutes.

## 7. Traffic Burst Check

```promql
sum(rate(app_requests_total[1m])) / clamp_min(avg_over_time(sum(rate(app_requests_total[1m]))[15m:]), 0.001)
```

Compares the current request rate to the recent average to spot sudden traffic bursts.

## 8. Memory Growth Trend

```promql
delta(avg(app_memory_usage_mb)[15m])
```

Shows how much memory usage increased over the last 15 minutes, which is useful for spotting leak-like growth.

## Quick Validation Tips

- If a query returns no data, confirm your app exposes `/metrics`.
- In Docker on macOS, `host.docker.internal` is commonly used so Prometheus can scrape an app running on the host.
- If your metric names differ, update both the detector environment variables and these queries.
