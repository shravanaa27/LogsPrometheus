#!/usr/bin/env python3
"""
dummy_metrics_service/app.py

Simulates three independent microservices (auth, payments, orders) and exposes
their live Prometheus metrics on /metrics (default port 8000).

Architecture mirrors log_generator.py and cognitive_verification_detector.py:
  - @dataclass config, every value overridable via environment variables
  - env_float / env_int / env_str helpers (no argparse needed)
  - One ServiceSimulator per service, each running in its own thread
  - Shared PrometheusMetrics object holds all labeled metric families
  - DummyMetricsService orchestrates startup, metrics HTTP server, shutdown

Simulation engine (same as log_generator.py):
  - Traffic: EMA-smoothed with random burst windows (4% probability)
  - Memory: gradual leak + periodic restart when threshold crossed
  - CPU: derived from traffic level + Gaussian noise
  - Latency: normal 50–200 ms; 6% chance of slow-anomaly 800–2000 ms
  - Errors: 5% baseline rate + 3% chance of multi-tick error burst
  - Day/night: sine wave modulates traffic, users, CPU

Adds on top of log_generator.py:
  - service labels (auth / payments / orders) instead of instance labels
  - app_active_users gauge (new — not in log_generator)
  - day/night sine-wave factor per service (with per-service phase offset)
  - structured JSON log per service written to logs/<service>.log

Dependencies:
  pip install prometheus_client
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List

from prometheus_client import Counter, Gauge, Histogram, start_http_server


LOG = logging.getLogger("dummy_metrics")


# ---------------------------------------------------------------------------
# Environment helpers  (same pattern as log_generator.py)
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
    """Sample from N(mean, std), clamped to ±2 sigma."""
    sample = random.gauss(mean, std)
    return _clamp(sample, mean - 2 * std, mean + 2 * std)


def _now_iso(jitter_ms: int = 0) -> str:
    ts = time.time() + jitter_ms / 1000.0
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Config dataclasses
# ---------------------------------------------------------------------------

@dataclass
class MetricsServerConfig:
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
    burst_probability: float = field(
        default_factory=lambda: env_float("ERROR_BURST_PROBABILITY", 0.03)
    )
    burst_duration_min: int = field(
        default_factory=lambda: env_int("ERROR_BURST_DURATION_MIN", 2)
    )
    burst_duration_max: int = field(
        default_factory=lambda: env_int("ERROR_BURST_DURATION_MAX", 9)
    )
    error_codes: List[int] = field(default_factory=lambda: [500, 502, 503])
    success_codes: List[int] = field(
        default_factory=lambda: [200, 200, 200, 200, 201, 204]
    )


@dataclass
class ActiveUsersConfig:
    night_min: float = field(default_factory=lambda: env_float("USERS_NIGHT_MIN", 50.0))
    day_max: float = field(default_factory=lambda: env_float("USERS_DAY_MAX", 200.0))
    noise_std: float = field(default_factory=lambda: env_float("USERS_NOISE_STD", 8.0))
    drop_probability: float = field(
        default_factory=lambda: env_float("USERS_DROP_PROBABILITY", 0.04)
    )
    drop_factor_min: float = field(
        default_factory=lambda: env_float("USERS_DROP_FACTOR_MIN", 0.15)
    )
    drop_factor_max: float = field(
        default_factory=lambda: env_float("USERS_DROP_FACTOR_MAX", 0.45)
    )
    drop_duration_min: int = field(
        default_factory=lambda: env_int("USERS_DROP_DURATION_MIN", 2)
    )
    drop_duration_max: int = field(
        default_factory=lambda: env_int("USERS_DROP_DURATION_MAX", 8)
    )


@dataclass
class SimulatorConfig:
    services: List[str] = field(
        default_factory=lambda: env_str("SERVICES", "auth,payments,orders").split(",")
    )
    log_dir: str = field(default_factory=lambda: env_str("LOG_DIR", "logs"))
    tick_min: float = field(default_factory=lambda: env_float("TICK_MIN", 0.5))
    tick_max: float = field(default_factory=lambda: env_float("TICK_MAX", 2.0))
    timestamp_jitter_ms: int = field(
        default_factory=lambda: env_int("TIMESTAMP_JITTER_MS", 80)
    )
    day_night_period_sec: float = field(
        default_factory=lambda: env_float("DAY_NIGHT_PERIOD_SEC", 300.0)
    )
    traffic: TrafficConfig = field(default_factory=TrafficConfig)
    cpu: CpuConfig = field(default_factory=CpuConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    latency: LatencyConfig = field(default_factory=LatencyConfig)
    error: ErrorConfig = field(default_factory=ErrorConfig)
    users: ActiveUsersConfig = field(default_factory=ActiveUsersConfig)


# ---------------------------------------------------------------------------
# PrometheusMetrics  (metric names match cognitive_verification_detector.py)
# ---------------------------------------------------------------------------

class PrometheusMetrics:
    """
    All metric families, labeled by service= so each service (auth/payments/orders)
    has its own time series.

    Metric names match exactly what cognitive_verification_detector.py reads:
      avg(app_cpu_usage_percent)
      avg(app_memory_usage_mb)
      sum(rate(app_requests_total[1m]))
      sum(rate(app_errors_total[1m])) / clamp_min(sum(rate(app_requests_total[1m])), 0.001)
      histogram_quantile(0.95, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))
    """

    def __init__(self) -> None:
        self.cpu_usage = Gauge(
            "app_cpu_usage_percent",
            "Simulated CPU usage percent",
            ["service"],
        )
        self.memory_usage = Gauge(
            "app_memory_usage_mb",
            "Simulated memory usage in MB",
            ["service"],
        )
        self.active_users = Gauge(
            "app_active_users",
            "Simulated number of active users",
            ["service"],
        )
        self.requests_total = Counter(
            "app_requests_total",
            "Total simulated requests",
            ["service"],
        )
        self.errors_total = Counter(
            "app_errors_total",
            "Total simulated errors",
            ["service"],
        )
        # Histogram so Prometheus can compute histogram_quantile
        self.request_latency = Histogram(
            "app_request_latency_seconds",
            "Simulated request latency in seconds",
            ["service"],
            buckets=[0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0],
        )


# ---------------------------------------------------------------------------
# ServiceSimulator  (same engine as log_generator.py InstanceSimulator)
# ---------------------------------------------------------------------------

class ServiceSimulator:
    """
    Simulates one microservice.

    On each tick:
      1. Advances traffic (EMA-smoothed, with burst windows)
      2. Leaks memory (resets on threshold — simulates restart)
      3. Derives CPU from traffic
      4. Computes latency (with random slow-anomaly injection)
      5. Decides error vs success and log level
      6. Updates all Prometheus metrics
      7. Writes one JSON log line to logs/<service>.log
    """

    _MESSAGES: Dict[str, List[str]] = {
        "INFO": [
            "Request processed successfully.",
            "Health check passed.",
            "Cache hit for request.",
            "Session token validated.",
            "Background job completed.",
            "Heartbeat acknowledged.",
            "User authentication successful.",
            "Database query returned {rows} rows.",
            "Upstream service responded in {lat}ms.",
            "Payment authorised in {lat}ms.",
        ],
        "WARN": [
            "High latency detected ({lat}ms). Possible downstream congestion.",
            "Response time exceeded SLA threshold ({lat}ms).",
            "Memory usage approaching restart threshold ({mem}MB).",
            "Traffic burst detected — rate limiting may activate.",
            "Connection pool at {pool}% capacity.",
            "Retry #{retry} for upstream dependency.",
            "Slow DB query logged ({lat}ms).",
            "CPU spike observed ({cpu}%).",
        ],
        "ERROR": [
            "Request failed with status {code}. Upstream timeout.",
            "Internal server error — see stack trace.",
            "Database connection refused. Status {code}.",
            "Downstream service returned {code}.",
            "Unhandled exception in request handler. Status {code}.",
            "Circuit breaker open — request rejected.",
            "Payload parsing failed. Status {code}.",
            "Write to backend storage failed. Status {code}.",
        ],
    }

    def __init__(
        self,
        service_name: str,
        config: SimulatorConfig,
        metrics: PrometheusMetrics,
        start_time: float,
    ) -> None:
        self.name = service_name
        self._cfg = config
        self._metrics = metrics
        self._start_time = start_time
        self._log_path = os.path.join(config.log_dir, f"{service_name}.log")

        # Per-service phase offset: prevents all services moving in lockstep
        self._phase = random.uniform(0, math.pi * 2)
        self._tick_count = 0

        # Memory state — gradual leak with restart
        self._memory_base = random.uniform(config.memory.base_min, config.memory.base_max)
        self._memory = self._memory_base
        self._memory_leak_rate = random.uniform(
            config.memory.leak_rate_min, config.memory.leak_rate_max
        )
        self._memory_restart_threshold = random.uniform(
            config.memory.restart_threshold_min, config.memory.restart_threshold_max
        )
        self._just_restarted = False

        # Traffic state — EMA-smoothed with burst windows
        self._traffic = random.uniform(config.traffic.normal_min, config.traffic.normal_max)
        self._burst_ticks_remaining = 0

        # Error burst state
        self._error_burst_ticks_remaining = 0

        # Active-user drop state
        self._users_drop_ticks_remaining = 0

        self._lock = threading.Lock()
        os.makedirs(config.log_dir, exist_ok=True)
        self._fh = open(self._log_path, "a", buffering=1, encoding="utf-8")

    # ------------------------------------------------------------------
    # Day/night factor
    # ------------------------------------------------------------------

    def _day_night(self) -> float:
        """0.0 = night  →  1.0 = day, using a sine wave with per-service phase."""
        t = time.time() - self._start_time
        omega = 2.0 * math.pi / self._cfg.day_night_period_sec
        s = math.sin(omega * t + self._phase)
        return (s + 1.0) / 2.0

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    def _update_traffic(self, day: float) -> None:
        tc = self._cfg.traffic
        if self._burst_ticks_remaining > 0:
            self._burst_ticks_remaining -= 1
            target = random.uniform(tc.burst_min, tc.burst_max)
        elif random.random() < tc.burst_probability:
            self._burst_ticks_remaining = random.randint(
                tc.burst_duration_min, tc.burst_duration_max
            )
            target = random.uniform(tc.burst_min, tc.burst_max)
        else:
            # Sine diurnal variation layered over uniform noise
            sine = 20.0 * math.sin(self._tick_count / 60.0 + self._phase)
            base = tc.normal_min + day * (tc.normal_max - tc.normal_min)
            target = base + sine + _gaussian_noise(0, 5)

        self._traffic = tc.ema_alpha * target + (1 - tc.ema_alpha) * self._traffic
        self._traffic = _clamp(self._traffic, 0.0, tc.burst_max)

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

    def _compute_active_users(self, day: float) -> float:
        uc = self._cfg.users
        mid = uc.night_min + day * (uc.day_max - uc.night_min)
        if self._users_drop_ticks_remaining > 0:
            mid *= random.uniform(uc.drop_factor_min, uc.drop_factor_max)
            self._users_drop_ticks_remaining -= 1
        elif random.random() < uc.drop_probability:
            self._users_drop_ticks_remaining = random.randint(
                uc.drop_duration_min, uc.drop_duration_max
            )
            mid *= random.uniform(uc.drop_factor_min, uc.drop_factor_max)
        mid += _gaussian_noise(0, uc.noise_std)
        return round(_clamp(mid, 5.0, 350.0), 1)

    def _compute_latency_ms(self) -> int:
        lc = self._cfg.latency
        if random.random() < lc.slow_probability:
            return int(_gaussian_noise((lc.slow_min + lc.slow_max) / 2.0, 200))
        base = lc.normal_min + (self._traffic / self._cfg.traffic.burst_max) * (
            lc.normal_max - lc.normal_min
        )
        return int(_gaussian_noise(base, 20))

    def _pick_status_and_level(self, latency_ms: int) -> tuple:
        ec = self._cfg.error
        lc = self._cfg.latency
        if random.random() < ec.error_probability or self._error_burst_ticks_remaining > 0:
            if self._error_burst_ticks_remaining > 0:
                self._error_burst_ticks_remaining -= 1
            elif random.random() < ec.burst_probability:
                self._error_burst_ticks_remaining = random.randint(
                    ec.burst_duration_min, ec.burst_duration_max
                )
            return random.choice(ec.error_codes), "ERROR"
        elif random.random() < ec.burst_probability and self._error_burst_ticks_remaining == 0:
            self._error_burst_ticks_remaining = random.randint(
                ec.burst_duration_min, ec.burst_duration_max
            )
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
        """Advance by one step: update state, push metrics, write log line."""
        self._tick_count += 1
        day = self._day_night()

        self._update_traffic(day)
        self._update_memory()

        cpu = self._compute_cpu()
        users = self._compute_active_users(day)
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

        # --- Push to Prometheus ---
        m = self._metrics
        m.cpu_usage.labels(service=self.name).set(cpu)
        m.memory_usage.labels(service=self.name).set(round(self._memory, 2))
        m.active_users.labels(service=self.name).set(users)
        m.requests_total.labels(service=self.name).inc()
        if level == "ERROR":
            m.errors_total.labels(service=self.name).inc()
        m.request_latency.labels(service=self.name).observe(latency_ms / 1000.0)

        # --- Write JSON log ---
        jitter = random.randint(-self._cfg.timestamp_jitter_ms, self._cfg.timestamp_jitter_ms)
        record: Dict[str, Any] = {
            "timestamp": _now_iso(jitter),
            "service": self.name,
            "level": level,
            "cpu_percent": cpu,
            "memory_mb": round(self._memory, 2),
            "active_users": users,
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

def _run_service(
    simulator: ServiceSimulator,
    config: SimulatorConfig,
    stop_event: threading.Event,
) -> None:
    """Thread body: tick the simulator until stop_event is set."""
    try:
        while not stop_event.is_set():
            simulator.tick()
            sleep_time = random.uniform(config.tick_min, config.tick_max)
            stop_event.wait(sleep_time)
    finally:
        simulator.close()


# ---------------------------------------------------------------------------
# DummyMetricsService  (mirrors LogGeneratorService)
# ---------------------------------------------------------------------------

class DummyMetricsService:
    """
    Orchestrates the full simulation:
      - Starts the Prometheus /metrics HTTP server
      - Creates one ServiceSimulator per service
      - Starts one daemon thread per service
      - Handles clean shutdown on KeyboardInterrupt
    """

    def __init__(self, config: SimulatorConfig, server_config: MetricsServerConfig) -> None:
        self._config = config
        self._server_config = server_config
        self._metrics = PrometheusMetrics()
        self._stop_event = threading.Event()
        self._start_time = time.time()

        self._simulators: List[ServiceSimulator] = [
            ServiceSimulator(svc, config, self._metrics, self._start_time)
            for svc in config.services
        ]
        self._threads: List[threading.Thread] = [
            threading.Thread(
                target=_run_service,
                args=(sim, config, self._stop_event),
                name=sim.name,
                daemon=True,
            )
            for sim in self._simulators
        ]

    def run_forever(self) -> None:
        LOG.info(
            "Starting Prometheus metrics server on %s:%d",
            self._server_config.host,
            self._server_config.port,
        )
        try:
            start_http_server(self._server_config.port, addr=self._server_config.host)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                LOG.error(
                    "Port %d is already in use. Another process is bound to this port "
                    "(often `log_generator.py` or a previous `app.py`).\n"
                    "  • Stop the other process, or\n"
                    "  • Use a free port: METRICS_PORT=8001 python3 app.py\n"
                    "  • macOS: lsof -i :%d   (find PID, then kill <pid>)",
                    self._server_config.port,
                    self._server_config.port,
                )
                raise SystemExit(1) from exc
            raise

        LOG.info(
            "Launching simulators for services: %s — logs in: %s",
            self._config.services,
            os.path.abspath(self._config.log_dir),
        )
        for thread in self._threads:
            thread.start()

        LOG.info(
            "Running. Metrics at http://localhost:%d/metrics — Ctrl+C to stop.",
            self._server_config.port,
        )

        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            LOG.info("Shutdown signal received. Stopping service threads...")
            self._stop_event.set()
            for thread in self._threads:
                thread.join(timeout=5)
            LOG.info("All services stopped cleanly.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    setup_logging()

    config = SimulatorConfig()
    server_config = MetricsServerConfig()

    LOG.info(
        "Dummy metrics service starting — services: %s, logs: %s, metrics port: %d",
        config.services,
        config.log_dir,
        server_config.port,
    )

    DummyMetricsService(config, server_config).run_forever()


if __name__ == "__main__":
    main()
