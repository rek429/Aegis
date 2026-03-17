"""Pure telemetry rules: absent/invalid measurements never prove physical recovery."""

import math
from dataclasses import dataclass, fields
from typing import Any


@dataclass(frozen=True)
class HealthConfig:
    battery_warning: float = 20
    battery_critical: float = 10
    battery_recovery: float = 25
    voltage_warning: float = 10.5
    voltage_critical: float = 9.5
    voltage_recovery: float = 11
    hot_warning: float = 55
    hot_critical: float = 70
    hot_recovery: float = 50
    cold_warning: float = -10
    cold_critical: float = -20
    cold_recovery: float = -5
    stale_warning_s: float = 3
    stale_critical_s: float = 5

    def __post_init__(self) -> None:
        if any(not math.isfinite(getattr(self, f.name)) for f in fields(self)):
            raise ValueError("nonfinite_health_threshold")
        if not (
            0
            <= self.battery_critical
            < self.battery_warning
            < self.battery_recovery
            <= 100
            and 0
            < self.voltage_critical
            < self.voltage_warning
            < self.voltage_recovery
            <= 12.6
            and self.cold_critical
            < self.cold_warning
            < self.cold_recovery
            < self.hot_recovery
            < self.hot_warning
            < self.hot_critical
            and 1 <= self.stale_warning_s < self.stale_critical_s <= 300
        ):
            raise ValueError("invalid_health_threshold_order")


@dataclass(frozen=True)
class Finding:
    subsystem: str
    severity: str | None  # None: recovery evidence; absent rule: no conclusion.
    evidence: dict[str, Any]


def evaluate(payload: dict[str, Any], config: HealthConfig) -> dict[str, Finding]:
    results: dict[str, Finding] = {}

    def low(
        name: str,
        field: str,
        warning: float,
        critical: float,
        recovery: float,
        subsystem: str,
    ) -> None:
        value = payload[field]
        if value <= warning or value >= recovery:
            results[name] = Finding(
                subsystem,
                "critical"
                if value <= critical
                else "warning"
                if value <= warning
                else None,
                {
                    field: value,
                    "warning": warning,
                    "critical": critical,
                    "recovery": recovery,
                },
            )

    low(
        "low_battery",
        "battery_percent",
        config.battery_warning,
        config.battery_critical,
        config.battery_recovery,
        "power",
    )
    low(
        "low_voltage",
        "bus_voltage_v",
        config.voltage_warning,
        config.voltage_critical,
        config.voltage_recovery,
        "power",
    )
    deficit = payload["unserved_power_w"]
    results["power_deficit"] = Finding(
        "power",
        "critical" if deficit > 1 else "warning" if deficit > 1e-9 else None,
        {"unserved_power_w": deficit},
    )
    valid = payload.get("sensor_validity", {}).get("temperature", True)
    results["sensor_invalid"] = Finding(
        "sensor", None if valid else "warning", {"temperature_valid": valid}
    )
    if valid:
        low(
            "cold_temperature",
            "temperature_c",
            config.cold_warning,
            config.cold_critical,
            config.cold_recovery,
            "thermal",
        )
        value = payload["temperature_c"]
        if value >= config.hot_warning or value <= config.hot_recovery:
            results["hot_temperature"] = Finding(
                "thermal",
                "critical"
                if value >= config.hot_critical
                else "warning"
                if value >= config.hot_warning
                else None,
                {
                    "temperature_c": value,
                    "warning": config.hot_warning,
                    "critical": config.hot_critical,
                    "recovery": config.hot_recovery,
                },
            )
    for subsystem, healthy in payload.get("subsystem_status", {}).items():
        results[f"{subsystem}_malfunction"] = Finding(
            subsystem, None if healthy else "critical", {"healthy": healthy}
        )
    return results


def load_config(path: str | None) -> HealthConfig:
    if path is None:
        return HealthConfig()
    from pathlib import Path

    from aegis_ground.protocol import strict_json

    with Path(path).open("rb") as source:
        raw = source.read(4097)
    if len(raw) > 4096:
        raise ValueError("health_config_too_large")
    value = strict_json(raw)
    names = {field.name for field in fields(HealthConfig)}
    if (
        not isinstance(value, dict)
        or set(value) - names
        or any(
            isinstance(item, bool) or not isinstance(item, (int, float))
            for item in value.values()
        )
    ):
        raise ValueError("invalid_health_config")
    return HealthConfig(**value)
