#!/usr/bin/env python3
"""
log_generator.py

Simulates production server logs for 5 independent instances and exposes
live Prometheus metrics on an HTTP /metrics endpoint so Prometheus can
scrape them.

Architecture (mirrors cognitive_verification_detector.py):
  - Dataclass-based config, all values overridable via environment variables
  - One InstanceSimulator per server instance, each running in its own thread
  - A shared PrometheusMetrics object holds all metric families (labeled by instance)
  - LogGeneratorService orchestrates startup, the metrics HTTP server, and shutdown

Data flow:
  log_generator.py  →  exposes :8000/metrics
  Prometheus        →  scrapes :8000/metrics every 15 s
  cognitive_verification_detector.py  →  reads from Prometheus, detects anomalies

Dependencies:
  pip install prometheus_client

Logs are written to:  logs/instance-1.log … logs/instance-5.log
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from prometheus_client import Counter, Gauge, Histogram, start_http_server


LOG = logging.getLogger("log_generator")


# ---------------------------------------------------------------------------
# Environment helpers  (same pattern as cognitive_verification_detector.py)
# ---------------------------------------------------------------------------

def setup_logging() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value is not None else default


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value is not None else default


def env_str(name: str, default: str) -> str:
    return os.getenv(name, default)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _gaussian_noise(mean: float, std: float) -> float:
    """Sample from a normal distribution, clamped to ±2 sigma."""
    sample = random.gauss(mean, std)
    return _clamp(sample, mean - 2 * std, mean + 2 * std)


def _now_iso(jitter_ms: int = 0) -> str:
    ts = time.time() + jitter_ms / 1000.0
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Config dataclasses  (all values configurable via environment variables)
# ---------------------------------------------------------------------------

@dataclass
class MetricsServerConfig:
    """Configuration for the Prometheus /metrics HTTP server."""
    host: str = field(default_factory=lambda: env_str("METRICS_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: env_int("METRICS_PORT", 8000))


@dataclass
class TrafficConfig:
    normal_min: float = field(default_factory=lambda: env_float("TRAFFIC_NORMAL_MIN", 10.0))
    normal_max: float = field(default_factory=lambda: env_float("TRAFFIC_NORMAL_MAX", 60.0))
    burst_min: float = field(default_factory=lambda: env_float("TRAFFIC_BURST_MIN", 150.0))
    burst_max: float = field(default_factory=lambda: env_float("TRAFFIC_BURST_MAX", 500.0))
    burst_probability: float = field(
        default_factory=lambda: env_float("TRAFFIC_BURST_PROBABILITY", 0.04)
    )
    burst_duration_min: int = field(
        default_factory=lambda: env_int("TRAFFIC_BURST_DURATION_MIN", 5)
    )
    burst_duration_max: int = field(
        default_factory=lambda: env_int("TRAFFIC_BURST_DURATION_MAX", 20)
    )
    ema_alpha: float = field(default_factory=lambda: env_float("TRAFFIC_EMA_ALPHA", 0.35))


@dataclass
class CpuConfig:
    base: float = field(default_factory=lambda: env_float("CPU_BASE", 5.0))
    traffic_scale: float = field(default_factory=lambda: env_float("CPU_TRAFFIC_SCALE", 0.18))
    noise_std: float = field(default_factory=lambda: env_float("CPU_NOISE_STD", 3.5))


@dataclass
class MemoryConfig:
    base_min: float = field(default_factory=lambda: env_float("MEMORY_BASE_MIN", 200.0))
    base_max: float = field(default_factory=lambda: env_float("MEMORY_BASE_MAX", 512.0))
    leak_rate_min: float = field(
        default_factory=lambda: env_float("MEMORY_LEAK_RATE_MIN", 0.5)
    )
    leak_rate_max: float = field(
        default_factory=lambda: env_float("MEMORY_LEAK_RATE_MAX", 2.5)
    )
    restart_threshold_min: float = field(
        default_factory=lambda: env_float("MEMORY_RESTART_THRESHOLD_MIN", 800.0)
    )
    restart_threshold_max: float = field(
        default_factory=lambda: env_float("MEMORY_RESTART_THRESHOLD_MAX", 1400.0)
    )


@dataclass
class LatencyConfig:
    normal_min: float = field(default_factory=lambda: env_float("LATENCY_NORMAL_MIN", 50.0))
    normal_max: float = field(default_factory=lambda: env_float("LATENCY_NORMAL_MAX", 200.0))
    slow_min: float = field(default_factory=lambda: env_float("LATENCY_SLOW_MIN", 800.0))
    slow_max: float = field(default_factory=lambda: env_float("LATENCY_SLOW_MAX", 2000.0))
    slow_probability: float = field(
        default_factory=lambda: env_float("LATENCY_SLOW_PROBABILITY", 0.06)
    )


@dataclass
class ErrorConfig:
    error_probability: float = field(
        default_factory=lambda: env_float("ERROR_PROBABILITY", 0.05)
    )
    error_codes: List[int] = field(default_factory=lambda: [500, 502, 503])
    success_codes: List[int] = field(
        default_factory=lambda: [200, 200, 200, 200, 201, 204]
    )


@dataclass
class GeneratorConfig:
    num_instances: int = field(
        default_factory=lambda: env_int("NUM_INSTANCES", 5)
    )
    log_dir: str = field(
        default_factory=lambda: env_str("LOG_DIR", "logs")
    )
    tick_min: float = field(default_factory=lambda: env_float("TICK_MIN", 0.2))
    tick_max: float = field(default_factory=lambda: env_float("TICK_MAX", 1.5))
    timestamp_jitter_ms: int = field(
        default_factory=lambda: env_int("TIMESTAMP_JITTER_MS", 80)
    )
    traffic: TrafficConfig = field(default_factory=TrafficConfig)
    cpu: CpuConfig = field(default_factory=CpuConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    latency: LatencyConfig = field(default_factory=LatencyConfig)
    error: ErrorConfig = field(default_factory=ErrorConfig)


# ---------------------------------------------------------------------------
# PrometheusMetrics
# Holds the metric families that match what cognitive_verification_detector.py reads.
# Each metric is labeled by `instance` so all 5 instances share one family.
# ---------------------------------------------------------------------------

class PrometheusMetrics:
    """
    Owns all prometheus_client metric objects.

    Metric names are intentionally identical to what cognitive_verification_detector.py
    queries via PromQL:
      - avg(app_cpu_usage_percent)
      - avg(app_memory_usage_mb)
      - sum(rate(app_requests_total[1m]))
      - sum(rate(app_errors_total[1m])) / ...
      - histogram_quantile(0.95, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))
    """

    def __init__(self) -> None:
        self.cpu_usage = Gauge(
            "app_cpu_usage_percent",
            "Simulated CPU usage percent",
            ["instance"],
        )
        self.memory_usage = Gauge(
            "app_memory_usage_mb",
            "Simulated memory usage in MB",
            ["instance"],
        )
        self.requests_total = Counter(
            "app_requests_total",
            "Total number of simulated requests",
            ["instance"],
        )
        self.errors_total = Counter(
            "app_errors_total",
            "Total number of simulated errors",
            ["instance"],
        )
        self.request_latency = Histogram(
            "app_request_latency_seconds",
            "Simulated request latency in seconds",
            ["instance"],
            # Buckets tuned for the latency range produced by the simulator
            buckets=[0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0],
        )


# ---------------------------------------------------------------------------
# InstanceSimulator
# ---------------------------------------------------------------------------

class InstanceSimulator:
    """
    Simulates one independent server instance.

    On each tick it:
      1. Advances internal state (traffic, memory, CPU)
      2. Updates the shared Prometheus metric gauges/counters/histograms
      3. Writes one structured JSON log line to logs/instance-N.log
    """

    _MESSAGES: Dict[str, List[str]] = {
        "INFO": [
            "Request processed successfully.",
            "Health check passed.",
            "Cache hit for request.",
            "Serving static asset.",
            "Session refreshed.",
            "Background job completed.",
            "Heartbeat acknowledged.",
            "User authentication successful.",
            "Database query returned {rows} rows.",
            "Upstream service responded in {lat}ms.",
        ],
        "WARN": [
            "High latency detected ({lat}ms). Possible downstream congestion.",
            "Response time exceeded SLA threshold ({lat}ms).",
            "Memory usage approaching restart threshold ({mem}MB).",
            "Traffic burst detected, rate-limiting may activate.",
            "Connection pool at {pool}% capacity.",
            "Retry #{retry} for upstream dependency.",
            "Slow query logged ({lat}ms).",
            "CPU spike observed ({cpu}%).",
        ],
        "ERROR": [
            "Request failed with status {code}. Upstream timeout.",
            "Internal server error processing request.",
            "Database connection refused. Status {code}.",
            "Downstream service returned {code}.",
            "Unhandled exception in request handler. Status {code}.",
            "Circuit breaker open — request rejected.",
            "Payload parsing failed. Status {code}.",
            "Write to backend failed. Status {code}.",
        ],
    }

    def __init__(
        self,
        instance_id: int,
        config: GeneratorConfig,
        metrics: PrometheusMetrics,
    ) -> None:
        self.name = f"instance-{instance_id}"
        self._cfg = config
        self._metrics = metrics
        self._log_path = os.path.join(config.log_dir, f"{self.name}.log")

        # Memory state
        self._memory_base = random.uniform(
            config.memory.base_min, config.memory.base_max
        )
        self._memory = self._memory_base
        self._memory_leak_rate = random.uniform(
            config.memory.leak_rate_min, config.memory.leak_rate_max
        )
        self._memory_restart_threshold = random.uniform(
            config.memory.restart_threshold_min, config.memory.restart_threshold_max
        )
        self._just_restarted = False

        # Traffic / burst state
        self._traffic = random.uniform(
            config.traffic.normal_min, config.traffic.normal_max
        )
        self._burst_ticks_remaining = 0

        # Sinusoidal phase offset so instances don't tick in lockstep
        self._phase = random.uniform(0, math.pi * 2)
        self._tick_count = 0

        self._lock = threading.Lock()
        os.makedirs(config.log_dir, exist_ok=True)
        # Line-buffered append so each JSON record is flushed immediately
        self._fh = open(self._log_path, "a", buffering=1, encoding="utf-8")

    # ------------------------------------------------------------------
    # Internal state helpers
    # ------------------------------------------------------------------

    def _update_traffic(self) -> None:
        tc = self._cfg.traffic
        if self._burst_ticks_remaining > 0:
            self._burst_ticks_remaining -= 1
            target = random.uniform(tc.burst_min, tc.burst_max)
        else:
            if random.random() < tc.burst_probability:
                self._burst_ticks_remaining = random.randint(
                    tc.burst_duration_min, tc.burst_duration_max
                )
                target = random.uniform(tc.burst_min, tc.burst_max)
            else:
                sine = 20 * math.sin(self._tick_count / 60 + self._phase)
                target = random.uniform(tc.normal_min, tc.normal_max) + sine

        self._traffic = tc.ema_alpha * target + (1 - tc.ema_alpha) * self._traffic
        self._traffic = _clamp(self._traffic, 0, tc.burst_max)

    def _update_memory(self) -> None:
        self._memory += self._memory_leak_rate + _gaussian_noise(0, 0.3)
        if self._memory >= self._memory_restart_threshold:
            self._memory = self._memory_base + random.uniform(-20, 20)
            self._just_restarted = True
        else:
            self._just_restarted = False

    def _compute_cpu(self) -> float:
        cc = self._cfg.cpu
        raw = cc.base + self._traffic * cc.traffic_scale + _gaussian_noise(0, cc.noise_std)
        return round(_clamp(raw, 0.5, 99.5), 2)

    def _compute_latency_ms(self) -> int:
        lc = self._cfg.latency
        if random.random() < lc.slow_probability:
            return int(_gaussian_noise((lc.slow_min + lc.slow_max) / 2, 200))
        base = lc.normal_min + (self._traffic / self._cfg.traffic.burst_max) * (
            lc.normal_max - lc.normal_min
        )
        return int(_gaussian_noise(base, 20))

    def _pick_status_and_level(self, latency_ms: int) -> tuple:
        ec = self._cfg.error
        lc = self._cfg.latency
        if random.random() < ec.error_probability:
            return random.choice(ec.error_codes), "ERROR"
        code = random.choice(ec.success_codes)
        level = "WARN" if latency_ms > lc.slow_min * 0.6 else "INFO"
        return code, level

    def _pick_message(self, level: str, code: int, latency_ms: int, cpu: float) -> str:
        tmpl = random.choice(self._MESSAGES[level])
        return tmpl.format(
            code=code,
            lat=latency_ms,
            cpu=round(cpu, 1),
            mem=round(self._memory, 1),
            rows=random.randint(1, 5000),
            pool=random.randint(60, 99),
            retry=random.randint(1, 5),
        )

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def tick(self) -> None:
        """Advance simulation by one step, update Prometheus metrics, write log."""
        self._tick_count += 1
        self._update_traffic()
        self._update_memory()

        cpu = self._compute_cpu()
        latency_ms = self._compute_latency_ms()
        code, level = self._pick_status_and_level(latency_ms)
        message = self._pick_message(level, code, latency_ms, cpu)

        if self._just_restarted:
            message = (
                f"Service restarted after memory threshold exceeded "
                f"({self._memory_restart_threshold:.0f}MB). Memory reset."
            )
            level = "WARN"
            code = 200

        # --- Update Prometheus metrics ---
        m = self._metrics
        m.cpu_usage.labels(instance=self.name).set(cpu)
        m.memory_usage.labels(instance=self.name).set(round(self._memory, 2))
        m.requests_total.labels(instance=self.name).inc()
        if level == "ERROR":
            m.errors_total.labels(instance=self.name).inc()
        # Histogram expects seconds, not milliseconds
        m.request_latency.labels(instance=self.name).observe(latency_ms / 1000.0)

        # --- Write JSON log line ---
        jitter = random.randint(-self._cfg.timestamp_jitter_ms, self._cfg.timestamp_jitter_ms)
        record: Dict[str, Any] = {
            "timestamp": _now_iso(jitter),
            "instance": self.name,
            "level": level,
            "cpu_percent": cpu,
            "memory_mb": round(self._memory, 2),
            "latency_ms": latency_ms,
            "status_code": code,
            "traffic_level": round(self._traffic, 2),
            "message": message,
        }

        with self._lock:
            self._fh.write(json.dumps(record) + "\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            self._fh.flush()
            self._fh.close()


# ---------------------------------------------------------------------------
# Worker thread
# ---------------------------------------------------------------------------

def _run_instance(
    instance: InstanceSimulator,
    config: GeneratorConfig,
    stop_event: threading.Event,
) -> None:
    try:
        while not stop_event.is_set():
            instance.tick()
            sleep_time = random.uniform(config.tick_min, config.tick_max)
            stop_event.wait(sleep_time)
    finally:
        instance.close()


# ---------------------------------------------------------------------------
# LogGeneratorService   (mirrors CognitiveVerificationDetector pattern)
# ---------------------------------------------------------------------------

class LogGeneratorService:
    """
    Orchestrates the full simulation:
      - Starts the Prometheus /metrics HTTP server
      - Creates one InstanceSimulator per instance
      - Starts one thread per instance
      - Handles clean shutdown on KeyboardInterrupt
    """

    def __init__(
        self,
        config: GeneratorConfig,
        server_config: MetricsServerConfig,
    ) -> None:
        self._config = config
        self._server_config = server_config
        self._metrics = PrometheusMetrics()
        self._stop_event = threading.Event()

        self._instances: List[InstanceSimulator] = [
            InstanceSimulator(i + 1, config, self._metrics)
            for i in range(config.num_instances)
        ]
        self._threads: List[threading.Thread] = [
            threading.Thread(
                target=_run_instance,
                args=(inst, config, self._stop_event),
                name=inst.name,
                daemon=True,
            )
            for inst in self._instances
        ]

    def run_forever(self) -> None:
        LOG.info(
            "Starting Prometheus metrics server on %s:%d",
            self._server_config.host,
            self._server_config.port,
        )
        start_http_server(self._server_config.port, addr=self._server_config.host)

        LOG.info(
            "Launching %d simulated server instances. Log dir: %s",
            self._config.num_instances,
            os.path.abspath(self._config.log_dir),
        )
        for thread in self._threads:
            thread.start()

        LOG.info(
            "All instances running. Metrics at http://%s:%d/metrics — Press Ctrl+C to stop.",
            self._server_config.host if self._server_config.host != "0.0.0.0" else "localhost",
            self._server_config.port,
        )

        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            LOG.info("Shutdown signal received. Waiting for threads to finish...")
            self._stop_event.set()
            for thread in self._threads:
                thread.join(timeout=5)
            LOG.info("All instances stopped cleanly.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    setup_logging()

    config = GeneratorConfig()
    server_config = MetricsServerConfig()

    LOG.info(
        "Log generator starting — instances: %d, logs: %s, metrics port: %d",
        config.num_instances,
        config.log_dir,
        server_config.port,
    )

    service = LogGeneratorService(config, server_config)
    service.run_forever()


if __name__ == "__main__":
    main()
