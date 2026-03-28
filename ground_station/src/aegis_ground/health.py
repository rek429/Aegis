"""Transactional health lifecycle, serialized with telemetry/boot identity changes."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from aegis_ground.health_rules import Finding, HealthConfig, evaluate
from aegis_ground.storage import Database, alert_events, alerts, commands, spacecraft


async def transition(
    connection: AsyncConnection,
    identity: str,
    boot: uuid.UUID,
    kind: str,
    finding: Finding,
    evidence: dict[str, Any],
    now: datetime,
    *,
    existing: dict[str, Any] | None = None,
    preloaded: bool = False,
) -> None:
    row = existing
    if not preloaded:
        found = (
            (
                await connection.execute(
                    select(alerts)
                    .where(
                        alerts.c.spacecraft_id == identity,
                        alerts.c.fault_type == kind,
                        alerts.c.status != "resolved",
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        row = dict(found) if found is not None else None
    details = {**evidence, "measurement": finding.evidence}
    if row is None:
        if finding.severity is None:
            return
        alert_id = uuid.uuid4()
        await connection.execute(
            insert(alerts).values(
                id=alert_id,
                spacecraft_id=identity,
                boot_id=boot,
                fault_type=kind,
                subsystem=finding.subsystem,
                severity=finding.severity,
                status="active",
                detected_at=now,
                updated_at=now,
                evidence=details,
            )
        )
        state = "active"
    else:
        alert_id = row["id"]
        if finding.severity is None:
            state = "resolved"
            await connection.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(status=state, updated_at=now, resolved_at=now, recovery=details)
            )
        else:
            await connection.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(severity=finding.severity, updated_at=now, evidence=details)
            )
            if finding.severity == row["severity"]:
                return  # No unbounded per-sample event spam.
            state = "severity_changed"
    await connection.execute(
        insert(alert_events).values(
            alert_id=alert_id, state=state, recorded_at=now, evidence=details
        )
    )


async def evaluate_reading(
    connection: AsyncConnection,
    message: dict[str, Any],
    received: datetime,
    config: HealthConfig,
    previous_sequence: int = 0,
) -> None:
    payload = message["payload"]
    # The caller already holds the spacecraft/stream locks. Fetch all open
    # rule states once, instead of issuing one SELECT for each healthy rule.
    rows = (
        (
            await connection.execute(
                select(alerts)
                .where(
                    alerts.c.spacecraft_id == message["spacecraft_id"],
                    alerts.c.status != "resolved",
                )
                .limit(16)
                .with_for_update()
            )
        )
        .mappings()
        .all()
    )
    if len(rows) >= 16:
        raise ValueError("health_open_rule_bound_exceeded")
    opened = {row["fault_type"]: dict(row) for row in rows}
    findings = evaluate(payload, config)
    findings["telemetry_stale"] = Finding("communication", None, {})
    if previous_sequence > 0:
        missing = payload["telemetry_sequence"] - previous_sequence - 1
        findings["telemetry_gap"] = Finding(
            "communication",
            "warning" if missing else None,
            {
                "missing_count": missing,
                "missing_from": previous_sequence + 1 if missing else None,
                "missing_through": payload["telemetry_sequence"] - 1
                if missing
                else None,
                "recovery_means": "contiguous_flow_only_not_restored_history",
            },
        )
    changes = {
        kind: finding
        for kind, finding in findings.items()
        if finding.severity is not None or kind in opened
    }
    if not changes:
        return
    detected = await connection.scalar(select(func.clock_timestamp()))
    assert isinstance(detected, datetime)
    evidence = {
        "boot_id": message["boot_id"],
        "telemetry_sequence": payload["telemetry_sequence"],
        "simulation_time_us": payload["simulation_time_us"],
        "received_at": received.isoformat(),
        "source": "validated_telemetry",
    }
    for kind, finding in changes.items():
        await transition(
            connection,
            message["spacecraft_id"],
            uuid.UUID(message["boot_id"]),
            kind,
            finding,
            evidence,
            detected,
            existing=opened.get(kind),
            preloaded=True,
        )


class HealthStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def maintain(self, identities: list[str]) -> None:
        if not 1 <= len(identities) <= 16:
            raise ValueError("invalid_health_identity_bound")

        async def operation() -> None:
            async with self.database.engine.begin() as connection:
                now = await connection.scalar(select(func.clock_timestamp()))
                assert isinstance(now, datetime)
                rows = (
                    (
                        await connection.execute(
                            select(spacecraft)
                            .where(spacecraft.c.id.in_(identities))
                            .order_by(spacecraft.c.id)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .all()
                )
                config = self.database.health_config
                for row in rows:
                    for kind, field in (
                        ("communication_stale", "last_message_at"),
                        ("telemetry_stale", "last_received_at"),
                    ):
                        last = row[field] or row["registered_at"]
                        age = max(0.0, (now - last).total_seconds())
                        severity = (
                            "critical"
                            if age >= config.stale_critical_s
                            else "warning"
                            if age >= config.stale_warning_s
                            else None
                        )
                        # Telemetry recovery requires a new reading.
                        if kind == "telemetry_stale" and severity is None:
                            continue
                        await transition(
                            connection,
                            row["id"],
                            row["active_boot_id"],
                            kind,
                            Finding("communication", severity, {"age_s": age}),
                            {
                                "source": "ground_freshness",
                                "boot_id": str(row["active_boot_id"]),
                                "last_observed_at": last.isoformat(),
                            },
                            now,
                        )

        await self.database._retry(operation)

    async def list(self, identity: str, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 100:
            raise ValueError("invalid_alert_limit")
        async with self.database.engine.connect() as connection:
            return [
                dict(row)
                for row in (
                    await connection.execute(
                        select(alerts)
                        .where(alerts.c.spacecraft_id == identity)
                        .order_by(alerts.c.detected_at.desc())
                        .limit(limit)
                    )
                ).mappings()
            ]

    async def get(self, alert_id: uuid.UUID) -> dict[str, Any] | None:
        async with self.database.engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(alerts).where(alerts.c.id == alert_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            result = dict(row)
            result["events"] = [
                dict(event)
                for event in (
                    await connection.execute(
                        select(alert_events)
                        .where(alert_events.c.alert_id == alert_id)
                        .order_by(alert_events.c.id.desc())
                        .limit(32)
                    )
                ).mappings()
            ]
            return result

    async def acknowledge(
        self, alert_id: uuid.UUID, command_id: uuid.UUID | None = None
    ) -> bool:
        async with self.database.engine.begin() as connection:
            row = (
                (
                    await connection.execute(
                        select(alerts).where(alerts.c.id == alert_id).with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return False
            if command_id is not None:
                match = await connection.scalar(
                    select(commands.c.command_id).where(
                        commands.c.command_id == command_id,
                        commands.c.spacecraft_id == row["spacecraft_id"],
                    )
                )
                if match is None:
                    raise ValueError("command_not_associated_with_spacecraft")
            if row["status"] != "active":
                return True
            now = await connection.scalar(select(func.clock_timestamp()))
            await connection.execute(
                update(alerts)
                .where(alerts.c.id == alert_id)
                .values(status="acknowledged", updated_at=now)
            )
            await connection.execute(
                insert(alert_events).values(
                    alert_id=alert_id,
                    state="acknowledged",
                    recorded_at=now,
                    evidence={"source": "local_operator", "proves_recovery": False},
                    command_id=command_id,
                )
            )
            return True
