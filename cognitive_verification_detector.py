#!/usr/bin/env python3
"""
Prometheus anomaly detector with cognitive verification.

Dependencies:
  pip install requests pandas numpy
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import requests


LOG = logging.getLogger("cognitive_verification")


def json_safe(obj: Any) -> Any:
    """
    Recursively convert numpy/pandas scalar types to native Python values so
    json.dumps() succeeds. Comparisons on pandas Series values often produce
    numpy.bool_ / numpy.float64, which are not JSON-serializable (stdlib
    reports them misleadingly as 'bool' / 'float').
    """
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, np.generic):
        val = obj.item()
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        return val
    return obj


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


def parse_duration(duration: str) -> timedelta:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    suffix = duration[-1]
    if suffix not in units:
        raise ValueError(f"Unsupported duration: {duration}")
    return timedelta(seconds=int(duration[:-1]) * units[suffix])


def safe_ratio(current: float, baseline: float, epsilon: float = 1e-9) -> float:
    if abs(baseline) <= epsilon:
        return np.inf if current > epsilon else 1.0
    return current / baseline


def clamp01(value: float) -> float:
    return float(max(0.0, min(1.0, value)))


def percent_change(ratio: float) -> float:
    if not np.isfinite(ratio):
        return 1000.0
    return (ratio - 1.0) * 100.0


def human_ratio(ratio: float) -> str:
    if not np.isfinite(ratio):
        return "rose sharply from near-zero baseline"
    if ratio >= 2.0:
        return f"increased by {percent_change(ratio):.0f}%"
    if ratio >= 1.0:
        return f"increased by {percent_change(ratio):.0f}%"
    return f"decreased by {abs(percent_change(ratio)):.0f}%"


@dataclass
class PrometheusConfig:
    base_url: str = field(
        default_factory=lambda: os.getenv(
            "PROMETHEUS_BASE_URL", "http://localhost:9090/api/v1/query_range"
        )
    )
    request_timeout_seconds: int = field(
        default_factory=lambda: env_int("PROMETHEUS_TIMEOUT_SECONDS", 10)
    )
    step: str = field(default_factory=lambda: os.getenv("PROMETHEUS_STEP", "30s"))


@dataclass
class WindowConfig:
    short_window: str = field(default_factory=lambda: os.getenv("SHORT_WINDOW", "5m"))
    long_window: str = field(default_factory=lambda: os.getenv("LONG_WINDOW", "15m"))
    poll_interval_seconds: int = field(
        default_factory=lambda: env_int("POLL_INTERVAL_SECONDS", 30)
    )

    @property
    def short_delta(self) -> timedelta:
        return parse_duration(self.short_window)

    @property
    def long_delta(self) -> timedelta:
        return parse_duration(self.long_window)


@dataclass
class SignalThreshold:
    zscore: float
    spike_ratio: float
    moving_ratio: float
    min_absolute: float = 0.0


@dataclass
class ThresholdConfig:
    cpu: SignalThreshold = field(
        default_factory=lambda: SignalThreshold(
            zscore=env_float("CPU_ZSCORE_THRESHOLD", 2.0),
            spike_ratio=env_float("CPU_SPIKE_RATIO_THRESHOLD", 1.35),
            moving_ratio=env_float("CPU_MOVING_RATIO_THRESHOLD", 1.20),
            min_absolute=env_float("CPU_MIN_ABSOLUTE", 70.0),
        )
    )
    latency: SignalThreshold = field(
        default_factory=lambda: SignalThreshold(
            zscore=env_float("LATENCY_ZSCORE_THRESHOLD", 2.0),
            spike_ratio=env_float("LATENCY_SPIKE_RATIO_THRESHOLD", 1.50),
            moving_ratio=env_float("LATENCY_MOVING_RATIO_THRESHOLD", 1.25),
            min_absolute=env_float("LATENCY_MIN_ABSOLUTE", 0.25),
        )
    )
    error_rate: SignalThreshold = field(
        default_factory=lambda: SignalThreshold(
            zscore=env_float("ERROR_RATE_ZSCORE_THRESHOLD", 2.0),
            spike_ratio=env_float("ERROR_RATE_SPIKE_RATIO_THRESHOLD", 2.00),
            moving_ratio=env_float("ERROR_RATE_MOVING_RATIO_THRESHOLD", 1.50),
            min_absolute=env_float("ERROR_RATE_MIN_ABSOLUTE", 0.02),
        )
    )
    memory: SignalThreshold = field(
        default_factory=lambda: SignalThreshold(
            zscore=env_float("MEMORY_ZSCORE_THRESHOLD", 2.0),
            spike_ratio=env_float("MEMORY_SPIKE_RATIO_THRESHOLD", 1.25),
            moving_ratio=env_float("MEMORY_MOVING_RATIO_THRESHOLD", 1.12),
            min_absolute=env_float("MEMORY_MIN_ABSOLUTE", 256.0),
        )
    )
    traffic: SignalThreshold = field(
        default_factory=lambda: SignalThreshold(
            zscore=env_float("TRAFFIC_ZSCORE_THRESHOLD", 2.5),
            spike_ratio=env_float("TRAFFIC_SPIKE_RATIO_THRESHOLD", 2.00),
            moving_ratio=env_float("TRAFFIC_MOVING_RATIO_THRESHOLD", 1.50),
            min_absolute=env_float("TRAFFIC_MIN_ABSOLUTE", 1.0),
        )
    )
    anomaly_score_threshold: float = field(
        default_factory=lambda: env_float("ANOMALY_SCORE_THRESHOLD", 0.65)
    )
    memory_leak_slope_mb_per_minute: float = field(
        default_factory=lambda: env_float("MEMORY_LEAK_SLOPE_MB_PER_MINUTE", 2.0)
    )
    memory_leak_monotonicity: float = field(
        default_factory=lambda: env_float("MEMORY_LEAK_MONOTONICITY_THRESHOLD", 0.75)
    )
    memory_leak_r2: float = field(
        default_factory=lambda: env_float("MEMORY_LEAK_R2_THRESHOLD", 0.65)
    )


@dataclass
class MetricQueryConfig:
    cpu: str = field(default_factory=lambda: os.getenv("QUERY_CPU", "avg(app_cpu_usage_percent)"))
    memory: str = field(
        default_factory=lambda: os.getenv("QUERY_MEMORY", "avg(app_memory_usage_mb)")
    )
    request_rate: str = field(
        default_factory=lambda: os.getenv(
            "QUERY_REQUEST_RATE", "sum(rate(app_requests_total[1m]))"
        )
    )
    error_rate: str = field(
        default_factory=lambda: os.getenv(
            "QUERY_ERROR_RATE",
            "sum(rate(app_errors_total[1m])) / clamp_min(sum(rate(app_requests_total[1m])), 0.001)",
        )
    )
    latency: str = field(
        default_factory=lambda: os.getenv(
            "QUERY_LATENCY",
            "histogram_quantile(0.95, sum(rate(app_request_latency_seconds_bucket[5m])) by (le))",
        )
    )

    def as_dict(self) -> Dict[str, str]:
        return {
            "cpu": self.cpu,
            "memory": self.memory,
            "request_rate": self.request_rate,
            "error_rate": self.error_rate,
            "latency": self.latency,
        }


@dataclass
class AnalysisSnapshot:
    metric_name: str
    current: float
    recent_mean: float
    baseline_mean: float
    baseline_std: float
    moving_average: float
    zscore: float
    spike_ratio: float
    moving_ratio: float
    sample_count: int


@dataclass
class SignalAssessment:
    name: str
    triggered: bool
    score: float
    explanation: str
    evidence: Dict[str, float]


class PrometheusClient:
    def __init__(self, config: PrometheusConfig) -> None:
        self.config = config
        self.session = requests.Session()

    def query_range(
        self,
        query: str,
        start: datetime,
        end: datetime,
    ) -> pd.Series:
        params = {
            "query": query,
            "start": start.timestamp(),
            "end": end.timestamp(),
            "step": self.config.step,
        }
        response = self.session.get(
            self.config.base_url,
            params=params,
            timeout=self.config.request_timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed: {payload}")

        result = payload.get("data", {}).get("result", [])
        if not result:
            return pd.Series(dtype="float64")

        aligned_series: List[pd.Series] = []
        for item in result:
            values = item.get("values", [])
            if not values:
                continue
            index = pd.to_datetime([float(ts) for ts, _ in values], unit="s", utc=True)
            data = pd.to_numeric([value for _, value in values], errors="coerce")
            aligned_series.append(pd.Series(data=data, index=index))

        if not aligned_series:
            return pd.Series(dtype="float64")

        combined = pd.concat(aligned_series, axis=1)
        aggregated = combined.sum(axis=1, min_count=1)
        aggregated = aggregated[~aggregated.index.duplicated(keep="last")]
        return aggregated.sort_index().dropna()


class TimeSeriesAnalyzer:
    def __init__(self, windows: WindowConfig, thresholds: ThresholdConfig) -> None:
        self.windows = windows
        self.thresholds = thresholds

    def analyze(self, metric_name: str, series: pd.Series) -> Optional[AnalysisSnapshot]:
        series = series.dropna().sort_index()
        if len(series) < 6:
            return None

        # Compare the last 5 minutes against the earlier part of the 15 minute window
        # so the detector reasons about fresh behavior versus a local baseline.
        recent_cutoff = series.index.max() - self.windows.short_delta
        recent = series[series.index >= recent_cutoff]
        baseline = series[series.index < recent_cutoff]

        if len(recent) < 2 or len(baseline) < 3:
            split_index = max(3, int(len(series) * 0.67))
            baseline = series.iloc[:split_index]
            recent = series.iloc[split_index:]
            if len(recent) < 2 or len(baseline) < 3:
                return None

        baseline_mean = float(baseline.mean())
        baseline_std = float(baseline.std(ddof=0))
        recent_mean = float(recent.mean())
        current = float(recent.iloc[-1])

        rolling_window = max(3, min(len(series) // 4, len(recent)))
        moving_average = float(series.rolling(rolling_window, min_periods=1).mean().iloc[-1])
        zscore = 0.0 if baseline_std < 1e-9 else (current - baseline_mean) / baseline_std
        spike_ratio = safe_ratio(recent_mean, baseline_mean)
        moving_ratio = safe_ratio(moving_average, baseline_mean)

        return AnalysisSnapshot(
            metric_name=metric_name,
            current=current,
            recent_mean=recent_mean,
            baseline_mean=baseline_mean,
            baseline_std=baseline_std,
            moving_average=moving_average,
            zscore=zscore,
            spike_ratio=spike_ratio,
            moving_ratio=moving_ratio,
            sample_count=len(series),
        )

    def detect_memory_leak(self, series: pd.Series) -> Optional[SignalAssessment]:
        series = series.dropna().sort_index()
        if len(series) < 6:
            return None

        x_minutes = np.arange(len(series), dtype=float) * (
            self.windows.long_delta.total_seconds() / 60.0 / max(len(series) - 1, 1)
        )
        y = series.to_numpy(dtype=float)
        slope, intercept = np.polyfit(x_minutes, y, 1)
        fitted = intercept + slope * x_minutes
        ss_res = float(np.sum((y - fitted) ** 2))
        ss_tot = float(np.sum((y - np.mean(y)) ** 2))
        r_squared = 1.0 if ss_tot < 1e-9 else 1.0 - (ss_res / ss_tot)

        diffs = np.diff(y)
        monotonicity = float(np.mean(diffs >= 0.0)) if len(diffs) else 0.0
        triggered = (
            slope >= self.thresholds.memory_leak_slope_mb_per_minute
            and monotonicity >= self.thresholds.memory_leak_monotonicity
            and r_squared >= self.thresholds.memory_leak_r2
        )

        score = clamp01(
            0.45 * (slope / max(self.thresholds.memory_leak_slope_mb_per_minute, 0.1))
            + 0.30 * monotonicity
            + 0.25 * r_squared
        )
        explanation = (
            f"Memory shows a sustained upward trend of {slope:.2f} MB/min "
            f"with monotonicity {monotonicity:.2f} and R^2 {r_squared:.2f}."
        )

        return SignalAssessment(
            name="memory_leak",
            triggered=triggered,
            score=score if triggered else min(score, 0.40),
            explanation=explanation,
            evidence={
                "slope_mb_per_minute": float(slope),
                "monotonicity": monotonicity,
                "r_squared": r_squared,
            },
        )


class CognitiveVerifier:
    def __init__(self, thresholds: ThresholdConfig) -> None:
        self.thresholds = thresholds
        self.signal_weights = {
            "cpu": 0.20,
            "latency": 0.24,
            "error_rate": 0.26,
            "memory": 0.12,
            "request_rate": 0.10,
            "memory_leak": 0.18,
        }

    def assess_signal(
        self,
        snapshot: Optional[AnalysisSnapshot],
        threshold: SignalThreshold,
        label: str,
        unit: str,
    ) -> Optional[SignalAssessment]:
        if snapshot is None:
            return None

        conditions = {
            "zscore": snapshot.zscore >= threshold.zscore,
            "spike": snapshot.spike_ratio >= threshold.spike_ratio,
            "moving_avg": snapshot.moving_ratio >= threshold.moving_ratio,
            "absolute": snapshot.current >= threshold.min_absolute,
        }
        supportive_hits = sum(conditions[key] for key in ("zscore", "spike", "moving_avg"))
        triggered = supportive_hits >= 2 and conditions["absolute"]

        zscore_score = clamp01(snapshot.zscore / max(threshold.zscore * 2.0, 0.1))
        spike_score = clamp01(snapshot.spike_ratio / max(threshold.spike_ratio * 2.0, 0.1))
        moving_score = clamp01(snapshot.moving_ratio / max(threshold.moving_ratio * 2.0, 0.1))
        severity = clamp01(0.5 * zscore_score + 0.3 * spike_score + 0.2 * moving_score)

        explanation = (
            f"{label} is {snapshot.zscore:.1f}σ above baseline, "
            f"{human_ratio(snapshot.spike_ratio)}, and current value is "
            f"{snapshot.current:.3f}{unit}."
        )

        return SignalAssessment(
            name=snapshot.metric_name,
            triggered=triggered,
            score=severity,
            explanation=explanation,
            evidence={
                "current": snapshot.current,
                "recent_mean": snapshot.recent_mean,
                "baseline_mean": snapshot.baseline_mean,
                "baseline_std": snapshot.baseline_std,
                "zscore": snapshot.zscore,
                "spike_ratio": snapshot.spike_ratio,
                "moving_ratio": snapshot.moving_ratio,
            },
        )

    def evaluate(self, signals: Dict[str, Optional[SignalAssessment]]) -> Dict[str, object]:
        missing_signals = [name for name, assessment in signals.items() if assessment is None]
        triggered_signals = [
            assessment.name
            for assessment in signals.values()
            if assessment is not None and assessment.triggered
        ]

        if len(missing_signals) == len(signals):
            return {
                "anomaly": False,
                "score": 0.0,
                "reason": "No usable Prometheus data was returned for the configured queries.",
                "triggered_signals": [],
                "signal_details": {},
            }

        weighted_score = 0.0
        reason_parts: List[str] = []
        for key, assessment in signals.items():
            if assessment is None:
                continue
            if assessment.triggered:
                weighted_score += self.signal_weights.get(key, 0.0) * assessment.score
                reason_parts.append(assessment.explanation)

        cpu = signals.get("cpu")
        latency = signals.get("latency")
        error_rate = signals.get("error_rate")
        memory = signals.get("memory")
        traffic = signals.get("request_rate")
        memory_leak = signals.get("memory_leak")

        cpu_triggered = bool(cpu and cpu.triggered)
        latency_triggered = bool(latency and latency.triggered)
        error_triggered = bool(error_rate and error_rate.triggered)
        memory_triggered = bool(memory and memory.triggered)
        traffic_triggered = bool(traffic and traffic.triggered)
        leak_triggered = bool(memory_leak and memory_leak.triggered)

        # This is the "cognitive verification" layer: correlated degradation earns a
        # higher score than any isolated metric spike.
        if cpu_triggered and latency_triggered:
            weighted_score += 0.18
            reason_parts.append(
                "CPU saturation is correlating with latency regression, which suggests user impact."
            )

        if cpu_triggered and latency_triggered and error_triggered:
            weighted_score += 0.24
            reason_parts.append(
                "CPU, latency, and error rate all moved together, so this is treated as a confirmed anomaly."
            )

        if traffic_triggered and (latency_triggered or error_triggered):
            weighted_score += 0.10
            reason_parts.append(
                "Traffic burst coincided with degraded performance, indicating load-related stress."
            )

        if traffic_triggered and not (latency_triggered or error_triggered):
            weighted_score -= 0.05
            reason_parts.append(
                "Traffic increased, but latency and error rate stayed healthy, so the burst alone is not treated as anomalous."
            )

        if cpu_triggered and not (latency_triggered or error_triggered):
            weighted_score = min(weighted_score, 0.35)
            reason_parts.append(
                "High CPU was observed in isolation, and the verifier intentionally down-ranks isolated CPU spikes."
            )

        if leak_triggered:
            weighted_score += 0.08
            reason_parts.append(
                "Memory is trending upward persistently, which is consistent with a possible leak."
            )

        if leak_triggered and memory_triggered:
            weighted_score += 0.08
            reason_parts.append(
                "Both memory level and memory trend are elevated, strengthening the leak hypothesis."
            )

        final_score = clamp01(weighted_score)
        anomaly = (
            final_score >= self.thresholds.anomaly_score_threshold
            or (cpu_triggered and latency_triggered and error_triggered)
            or (leak_triggered and memory_triggered and latency_triggered)
        )

        if not reason_parts:
            reason = "All monitored signals are within expected bounds for the current baseline."
        else:
            reason = " ".join(reason_parts)
            if missing_signals:
                reason += f" Some signals had insufficient data: {', '.join(sorted(missing_signals))}."

        return {
            "anomaly": anomaly,
            "score": round(final_score, 3),
            "reason": reason,
            "triggered_signals": triggered_signals,
            "signal_details": {
                key: {
                    "triggered": value.triggered,
                    "score": round(value.score, 3),
                    "explanation": value.explanation,
                    "evidence": value.evidence,
                }
                for key, value in signals.items()
                if value is not None
            },
        }


class CognitiveVerificationDetector:
    def __init__(
        self,
        prometheus: PrometheusClient,
        queries: MetricQueryConfig,
        windows: WindowConfig,
        thresholds: ThresholdConfig,
    ) -> None:
        self.prometheus = prometheus
        self.queries = queries
        self.windows = windows
        self.thresholds = thresholds
        self.analyzer = TimeSeriesAnalyzer(windows, thresholds)
        self.verifier = CognitiveVerifier(thresholds)

    def fetch_metrics(self) -> Dict[str, pd.Series]:
        end = datetime.now(timezone.utc)
        start = end - self.windows.long_delta

        series_map: Dict[str, pd.Series] = {}
        for metric_name, query in self.queries.as_dict().items():
            LOG.debug("Querying Prometheus for %s with %s", metric_name, query)
            series_map[metric_name] = self.prometheus.query_range(query=query, start=start, end=end)
        return series_map

    def run_once(self) -> Dict[str, object]:
        metrics = self.fetch_metrics()
        snapshots = {
            metric_name: self.analyzer.analyze(metric_name, series)
            for metric_name, series in metrics.items()
        }

        signals: Dict[str, Optional[SignalAssessment]] = {
            "cpu": self.verifier.assess_signal(snapshots["cpu"], self.thresholds.cpu, "CPU", "%"),
            "latency": self.verifier.assess_signal(
                snapshots["latency"], self.thresholds.latency, "Latency p95", "s"
            ),
            "error_rate": self.verifier.assess_signal(
                snapshots["error_rate"], self.thresholds.error_rate, "Error rate", ""
            ),
            "memory": self.verifier.assess_signal(
                snapshots["memory"], self.thresholds.memory, "Memory", "MB"
            ),
            "request_rate": self.verifier.assess_signal(
                snapshots["request_rate"], self.thresholds.traffic, "Traffic", " req/s"
            ),
            "memory_leak": self.analyzer.detect_memory_leak(metrics["memory"]),
        }

        result = self.verifier.evaluate(signals)
        result["timestamp"] = datetime.now(timezone.utc).isoformat()
        result["windows"] = {
            "short": self.windows.short_window,
            "long": self.windows.long_window,
            "step": self.prometheus.config.step,
        }
        result["latest_values"] = {
            name: round(float(series.iloc[-1]), 6) if not series.empty else None
            for name, series in metrics.items()
        }
        return result

    def run_forever(self) -> None:
        while True:
            try:
                result = self.run_once()
                LOG.info(json.dumps(json_safe(result), sort_keys=True))
            except requests.RequestException as exc:
                LOG.exception("Prometheus request failed: %s", exc)
            except Exception as exc:  # noqa: BLE001 - top-level daemon guard
                LOG.exception("Detector iteration failed: %s", exc)

            time.sleep(self.windows.poll_interval_seconds)


def main() -> None:
    setup_logging()

    prometheus_config = PrometheusConfig()
    window_config = WindowConfig()
    threshold_config = ThresholdConfig()
    query_config = MetricQueryConfig()

    LOG.info(
        "Starting cognitive verification detector against %s with windows %s/%s",
        prometheus_config.base_url,
        window_config.short_window,
        window_config.long_window,
    )

    detector = CognitiveVerificationDetector(
        prometheus=PrometheusClient(prometheus_config),
        queries=query_config,
        windows=window_config,
        thresholds=threshold_config,
    )
    detector.run_forever()


if __name__ == "__main__":
    main()
