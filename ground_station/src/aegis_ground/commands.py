"""Durable, bounded command lifecycle. Socket writes never establish application."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from aegis_ground.fleet_schema import profiles
from aegis_ground.protocol import Message, Protocol, ProtocolError, canonical_digest
from aegis_ground.storage import (
    Database,
    command_attempts,
    command_events,
    commands,
    spacecraft,
)

PENDING = ("queued", "sent", "accepted")
TRANSITIONS = {
    "queued": {"sent", "timed_out", "rejected"},
    "sent": {"accepted", "applied", "rejected", "unknown"},
    "accepted": {"applied", "rejected", "unknown"},
    "unknown": {"applied", "rejected"},
    "applied": set(),
    "rejected": set(),
    "timed_out": set(),
}


class CommandError(ValueError):
    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.status = status


def utc(value: datetime) -> str:
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def payload(row: Message) -> Message:
    return {
        "command_id": str(row["command_id"]),
        "target_boot_id": str(row["target_boot_id"]),
        "name": row["name"],
        "arguments": row["arguments"],
        "created_at": utc(row["created_at"]),
        "expires_at": utc(row["expires_at"]),
    }


def validate_applied_result(row: Message, result: Message) -> None:
    required = {
        "simulation_time_us",
        "applied_at_simulation_time_us",
        "physics_step_us",
        "applied_commands",
    }
    if (
        not required <= result.keys()
        or result["physics_step_us"] <= 0
        or result["applied_commands"] <= 0
    ):
        raise ProtocolError("unverifiable_command_result")
    if (
        result["simulation_time_us"] != result["applied_at_simulation_time_us"]
        or result["simulation_time_us"] % result["physics_step_us"]
    ):
        raise ProtocolError("unverifiable_command_result")
    name, arguments = row["name"], row["arguments"]
    if name == "set_mode" and result.get("mode") != arguments["mode"]:
        raise ProtocolError("command_result_mismatch")
    if (
        name == "set_telemetry_rate"
        and result.get("telemetry_rate_hz") != arguments["hz"]
    ):
        raise ProtocolError("command_result_mismatch")
    if name == "clear_fault" and (
        arguments["fault_id"] != "telemetry_overflow"
        or result.get("fault_id") != arguments["fault_id"]
        or result.get("fault_active") is not False
    ):
        raise ProtocolError("command_result_mismatch")
    if (
        name == "request_status"
        and not {"mode", "telemetry_rate_hz", "battery_percent", "temperature_c"}
        <= result.keys()
    ):
        raise ProtocolError("unverifiable_command_result")
    if name == "request_diagnostics" and (
        not {
            "queue_depth",
            "telemetry_drops",
            "pending_commands",
            "telemetry_overflow_latched",
            "supported_faults",
        }
        <= result.keys()
        or result["supported_faults"] != ["telemetry_overflow"]
    ):
        raise ProtocolError("unverifiable_command_result")


async def lock(connection: AsyncConnection) -> datetime:
    # Cross-process command admission/transition serialization, scoped to this DB.
    await connection.execute(text("SELECT pg_advisory_xact_lock(41507105)"))
    value = await connection.scalar(select(func.clock_timestamp()))
    assert isinstance(value, datetime)
    return value


async def transition(
    connection: AsyncConnection,
    row: Message,
    status: str,
    now: datetime,
    reason: str | None = None,
    **changes: Any,
) -> None:
    if status not in TRANSITIONS[row["status"]]:
        raise CommandError("invalid_command_transition")
    await connection.execute(
        insert(command_events).values(
            command_id=row["command_id"],
            from_status=row["status"],
            to_status=status,
            reason_code=reason,
            recorded_at=now,
            details=changes.pop("evidence", {}),
        )
    )
    await connection.execute(
        update(commands)
        .where(commands.c.command_id == row["command_id"])
        .values(status=status, status_at=now, reason_code=reason, **changes)
    )
    row.update(status=status, status_at=now, reason_code=reason, **changes)


class CommandStore:
    def __init__(self, database: Database, protocol: Protocol) -> None:
        self.database, self.protocol = database, protocol

    def validate_request(self, identity: str, request: Message) -> None:
        if set(request) != {
            "command_id",
            "target_boot_id",
            "expires_at",
            "name",
            "arguments",
        }:
            raise CommandError("invalid_command_fields", 422)
        try:
            self.protocol.encode(
                {
                    "protocol_version": 1,
                    "message_type": "command",
                    "source": "ground",
                    "spacecraft_id": identity,
                    "boot_id": str(uuid.uuid4()),
                    "sequence": 1,
                    "sent_at": utc(datetime.now(UTC)),
                    "payload": request,
                }
            )
        except (ProtocolError, TypeError, ValueError) as exc:
            raise CommandError("invalid_command", 422) from exc

    async def submit(
        self, identity: str, request: Message, *, operator_session: str | None = None
    ) -> Message:
        self.validate_request(identity, request)
        fingerprint = canonical_digest({"spacecraft_id": identity, **request})
        command_id = uuid.UUID(request["command_id"])

        async def operation() -> Message:
            async with self.database.engine.begin() as connection:
                kind = await connection.scalar(
                    select(profiles.c.kind).where(profiles.c.id == identity)
                )
                if kind == "external":
                    raise CommandError("external_spacecraft_telemetry_only", 403)
                actor = None
                if operator_session is not None:
                    from fastapi import HTTPException

                    from aegis_ground.security import (
                        audit,
                        principal,
                        rate,
                        security_lock,
                    )
                    from aegis_ground.security_schema import command_actors

                    await security_lock(connection)
                    actor = await principal(connection, operator_session)
                    if actor["role"] not in {"operator", "administrator"}:
                        raise HTTPException(403, "operator_required")
                    if not await rate(connection, "command:" + str(actor["id"]), 8, 1):
                        raise HTTPException(429, "command_rate_exceeded")
                now = await lock(connection)
                existing = (
                    (
                        await connection.execute(
                            select(commands).where(commands.c.command_id == command_id)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if existing:
                    if actor is not None:
                        owner = await connection.scalar(
                            select(command_actors.c.operator_id).where(
                                command_actors.c.command_id == command_id
                            )
                        )
                        if owner != actor["id"]:
                            raise HTTPException(403, "command_owned_by_another_actor")
                    if existing["fingerprint"] != fingerprint:
                        raise CommandError("conflicting_command_id")
                    if actor is not None:
                        await audit(
                            connection,
                            actor["id"],
                            "command_duplicate",
                            str(command_id),
                            "existing_intent",
                        )
                    return public(dict(existing))
                craft = (
                    (
                        await connection.execute(
                            select(spacecraft)
                            .where(spacecraft.c.id == identity)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if craft is None:
                    raise CommandError("spacecraft_not_found", 404)
                if craft["active_boot_id"] != uuid.UUID(request["target_boot_id"]):
                    raise CommandError("target_boot_mismatch")
                expires = datetime.fromisoformat(
                    request["expires_at"].replace("Z", "+00:00")
                )
                if not now < expires <= now + timedelta(seconds=60):
                    raise CommandError("invalid_command_lifetime", 422)
                total = await connection.scalar(
                    select(func.count())
                    .select_from(commands)
                    .where(commands.c.status.in_(PENDING))
                )
                per_craft = await connection.scalar(
                    select(func.count())
                    .select_from(commands)
                    .where(
                        commands.c.status.in_(PENDING),
                        commands.c.spacecraft_id == identity,
                    )
                )
                if int(total or 0) >= 256 or int(per_craft or 0) >= 64:
                    raise CommandError("command_queue_full", 429)
                row = dict(
                    (
                        await connection.execute(
                            insert(commands)
                            .values(
                                command_id=command_id,
                                spacecraft_id=identity,
                                target_boot_id=craft["active_boot_id"],
                                name=request["name"],
                                arguments=request["arguments"],
                                fingerprint=fingerprint,
                                created_at=now,
                                expires_at=expires,
                                status="queued",
                                status_at=now,
                            )
                            .returning(commands)
                        )
                    )
                    .mappings()
                    .one()
                )
                if actor is not None:
                    await connection.execute(
                        insert(command_actors).values(
                            command_id=command_id, operator_id=actor["id"]
                        )
                    )
                    await audit(
                        connection,
                        actor["id"],
                        "command_submitted",
                        str(command_id),
                        "queued",
                    )
                await connection.execute(
                    insert(command_events).values(
                        command_id=command_id,
                        from_status=None,
                        to_status="queued",
                        recorded_at=now,
                        details={},
                    )
                )
                return public(row)

        return await self.database._retry(operation)

    async def _sweep(
        self,
        connection: AsyncConnection,
        identity: str,
        boot: uuid.UUID,
        owner: uuid.UUID,
        now: datetime,
    ) -> None:
        rows = (
            await connection.execute(
                select(commands)
                .where(
                    commands.c.spacecraft_id == identity,
                    commands.c.status.in_(PENDING),
                    or_(
                        commands.c.target_boot_id != boot,
                        and_(
                            commands.c.status == "queued", commands.c.expires_at <= now
                        ),
                        and_(
                            commands.c.status != "queued",
                            or_(
                                commands.c.owner_boot_id != owner,
                                commands.c.outcome_deadline <= now,
                            ),
                        ),
                    ),
                )
                .order_by(commands.c.id)
                .limit(16)
                .with_for_update()
            )
        ).mappings()
        for value in rows:
            await self._settle(connection, dict(value), boot, owner, now)

    async def _settle(
        self,
        connection: AsyncConnection,
        row: Message,
        boot: uuid.UUID,
        owner: uuid.UUID,
        now: datetime,
    ) -> None:
        if row["target_boot_id"] != boot:
            await transition(
                connection,
                row,
                "rejected" if row["status"] == "queued" else "unknown",
                now,
                "target_boot_changed",
            )
        elif row["status"] == "queued" and row["expires_at"] <= now:
            await transition(connection, row, "timed_out", now, "expired_before_send")
        elif row["status"] != "queued" and row["owner_boot_id"] != owner:
            await transition(connection, row, "unknown", now, "collector_restarted")
        elif row["status"] != "queued" and row["outcome_deadline"] <= now:
            await transition(
                connection, row, "unknown", now, "execution_evidence_missing"
            )

    async def maintain(self, owner_id: str) -> None:
        # Single-collector lifecycle maintenance also expires intents for craft
        # provisioned in an earlier run but currently disconnected/unprovisioned.
        owner = uuid.UUID(owner_id)

        async def operation() -> None:
            async with self.database.engine.begin() as connection:
                now = await lock(connection)
                due = or_(
                    commands.c.target_boot_id != spacecraft.c.active_boot_id,
                    and_(commands.c.status == "queued", commands.c.expires_at <= now),
                    and_(
                        commands.c.status != "queued",
                        or_(
                            commands.c.owner_boot_id != owner,
                            commands.c.outcome_deadline <= now,
                        ),
                    ),
                )
                rows = (
                    await connection.execute(
                        select(commands, spacecraft.c.active_boot_id)
                        .join(spacecraft, spacecraft.c.id == commands.c.spacecraft_id)
                        .where(commands.c.status.in_(PENDING), due)
                        .order_by(commands.c.id)
                        .limit(16)
                        .with_for_update(of=commands)
                    )
                ).mappings()
                for value in rows:
                    row = dict(value)
                    active = row.pop("active_boot_id")
                    await self._settle(connection, row, active, owner, now)

        await self.database._retry(operation)

    async def claim(self, identity: str, boot_id: str, owner_id: str) -> Message | None:
        boot, owner, attempt_id = uuid.UUID(boot_id), uuid.UUID(owner_id), uuid.uuid4()

        async def operation() -> Message | None:
            async with self.database.engine.begin() as connection:
                kind = await connection.scalar(
                    select(profiles.c.kind).where(profiles.c.id == identity)
                )
                if kind == "external":
                    return None
                now = await lock(connection)
                previous = (
                    (
                        await connection.execute(
                            select(command_attempts).where(
                                command_attempts.c.attempt_id == attempt_id
                            )
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if previous:
                    row = dict(
                        (
                            await connection.execute(
                                select(commands).where(
                                    commands.c.command_id == previous["command_id"]
                                )
                            )
                        )
                        .mappings()
                        .one()
                    )
                    return {"attempt_id": attempt_id, "payload": payload(row)}
                active = await connection.scalar(
                    select(spacecraft.c.active_boot_id).where(
                        spacecraft.c.id == identity
                    )
                )
                if active != boot:
                    return None
                await self._sweep(connection, identity, boot, owner, now)
                value = (
                    (
                        await connection.execute(
                            select(commands)
                            .where(
                                commands.c.spacecraft_id == identity,
                                commands.c.target_boot_id == boot,
                                commands.c.expires_at > now,
                                or_(
                                    commands.c.status == "queued",
                                    and_(
                                        commands.c.status.in_(("sent", "accepted")),
                                        commands.c.attempt_count < 3,
                                        commands.c.next_attempt_at <= now,
                                    ),
                                ),
                            )
                            .order_by(commands.c.id)
                            .limit(1)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if value is None:
                    return None
                row = dict(value)
                ordinal = row["attempt_count"] + 1
                await connection.execute(
                    insert(command_attempts).values(
                        attempt_id=attempt_id,
                        command_id=row["command_id"],
                        ordinal=ordinal,
                        collector_boot_id=owner,
                        prepared_at=now,
                    )
                )
                updates = {
                    "owner_boot_id": owner,
                    "attempt_count": ordinal,
                    "first_sent_at": row["first_sent_at"] or now,
                    "outcome_deadline": row["outcome_deadline"]
                    or min(row["expires_at"], now + timedelta(seconds=8)),
                    "next_attempt_at": now + timedelta(seconds=1),
                }
                if row["status"] == "queued":
                    await transition(
                        connection,
                        row,
                        "sent",
                        now,
                        "attempt_prepared_before_io",
                        **updates,
                    )
                else:
                    await connection.execute(
                        update(commands)
                        .where(commands.c.command_id == row["command_id"])
                        .values(**updates)
                    )
                return {"attempt_id": attempt_id, "payload": payload(row)}

        return await self.database._retry(operation)

    async def authorized(
        self, attempt_id: uuid.UUID, identity: str, boot_id: str, owner_id: str
    ) -> bool:
        async with self.database.engine.connect() as connection:
            now = await connection.scalar(select(func.clock_timestamp()))
            row = (
                (
                    await connection.execute(
                        select(commands, command_attempts.c.collector_boot_id)
                        .join(
                            command_attempts,
                            command_attempts.c.command_id == commands.c.command_id,
                        )
                        .where(command_attempts.c.attempt_id == attempt_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            active = await connection.scalar(
                select(spacecraft.c.active_boot_id).where(spacecraft.c.id == identity)
            )
            return bool(
                row
                and row["spacecraft_id"] == identity
                and row["target_boot_id"] == active == uuid.UUID(boot_id)
                and row["collector_boot_id"] == uuid.UUID(owner_id)
                and row["status"] in ("sent", "accepted")
                and row["expires_at"] > now
                and row["outcome_deadline"] > now
            )

    async def written(self, attempt_id: uuid.UUID, sequence: int) -> None:
        async def operation() -> None:
            async with self.database.engine.begin() as connection:
                await connection.execute(
                    update(command_attempts)
                    .where(
                        command_attempts.c.attempt_id == attempt_id,
                        command_attempts.c.socket_written_at.is_(None),
                    )
                    .values(
                        socket_written_at=func.clock_timestamp(), wire_sequence=sequence
                    )
                )

        await self.database._retry(operation)

    async def acknowledge(self, identity: str, boot_id: str, message: Message) -> bool:
        self.protocol.encode(message)
        if (
            message["message_type"] != "command_ack"
            or message["spacecraft_id"] != identity
            or message["boot_id"] != boot_id
        ):
            raise ProtocolError("command_ack_identity_mismatch")
        value = message["payload"]

        async def operation() -> bool:
            async with self.database.engine.begin() as connection:
                now = await lock(connection)
                found = (
                    (
                        await connection.execute(
                            select(commands)
                            .where(
                                commands.c.command_id == uuid.UUID(value["command_id"])
                            )
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if found is None:
                    return False
                row = dict(found)
                if (
                    row["spacecraft_id"] != identity
                    or str(row["target_boot_id"]) != boot_id
                    or value["spacecraft_boot_id"] != boot_id
                ):
                    raise ProtocolError("command_ack_identity_mismatch")
                if row["attempt_count"] == 0:
                    raise ProtocolError("unsolicited_command_ack")
                if (
                    row["status"] in ("sent", "accepted")
                    and now >= row["outcome_deadline"]
                ):
                    await transition(
                        connection, row, "unknown", now, "execution_evidence_missing"
                    )
                status = value["status"]
                if status == row["status"]:
                    if status in ("applied", "rejected") and (
                        row["result"] != value["result"]
                        or row["reason_code"] != value["reason_code"]
                    ):
                        raise ProtocolError("conflicting_command_ack")
                    return True
                if status == "accepted" and row["status"] in (
                    "unknown",
                    "applied",
                    "rejected",
                ):
                    return True
                if status not in TRANSITIONS[row["status"]]:
                    raise ProtocolError("invalid_command_ack_transition")
                if status == "applied":
                    validate_applied_result(row, value["result"])
                late = row["status"] == "unknown" or now >= row["expires_at"]
                await transition(
                    connection,
                    row,
                    status,
                    now,
                    value["reason_code"],
                    result=value["result"],
                    late_result=late,
                    evidence={
                        "ack_sent_at": message["sent_at"],
                        "spacecraft_boot_id": boot_id,
                        "late": late,
                    },
                )
                return True

        return await self.database._retry(operation)

    async def get(self, command_id: str) -> Message | None:
        async with self.database.engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        select(commands).where(
                            commands.c.command_id == uuid.UUID(command_id)
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            result = public(dict(row))
            for name, table in (
                ("attempts", command_attempts),
                ("events", command_events),
            ):
                order = table.c.ordinal if name == "attempts" else table.c.id
                result[name] = [
                    dict(value)
                    for value in (
                        await connection.execute(
                            select(table)
                            .where(table.c.command_id == row["command_id"])
                            .order_by(order)
                            .limit(32)
                        )
                    ).mappings()
                ]
            return result

    async def list(
        self, identity: str, limit: int, before: int | None
    ) -> list[Message]:
        query = (
            select(commands)
            .where(commands.c.spacecraft_id == identity)
            .order_by(commands.c.id.desc())
            .limit(limit)
        )
        if before is not None:
            query = query.where(commands.c.id < before)
        async with self.database.engine.connect() as connection:
            return [
                public(dict(row))
                for row in (await connection.execute(query)).mappings()
            ]


def public(row: Message) -> Message:
    return {key: value for key, value in row.items() if key != "fingerprint"}
