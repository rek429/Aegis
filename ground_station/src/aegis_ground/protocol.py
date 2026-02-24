"""AEGIS v1: bounded strict JSON, local schemas, and four-byte TCP framing."""

import asyncio
import hashlib
import json
import math
import struct
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

MAX_PAYLOAD = 16_384
MAX_INTEGER = 2**53 - 1
MAX_DEPTH = 8
MESSAGE_TYPES = (
    "hello",
    "hello_ack",
    "telemetry",
    "heartbeat",
    "command",
    "command_ack",
    "error",
)
Message = dict[str, Any]
Checkpoint = tuple[
    int, int, int
]  # Last durable wire, telemetry and simulation-time values.


def canonical_digest(value: Any) -> str:
    """Stable content identity, normalizing equivalent integral numeric spellings."""

    def normalize(item: Any) -> Any:
        if isinstance(item, dict):
            return {key: normalize(child) for key, child in item.items()}
        if isinstance(item, list):
            return [normalize(child) for child in item]
        if isinstance(item, float) and item.is_integer():
            return int(item)
        return item

    raw = json.dumps(
        normalize(value), sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


class ProtocolError(ValueError):
    """Fixed diagnostic code only; never includes a raw frame or credential."""


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate_key")
        result[key] = value
    return result


def _constant(_: str) -> None:
    raise ProtocolError("invalid_number")


def _tree(value: Any, depth: int = 0) -> None:
    if isinstance(value, (dict, list)):
        if depth >= MAX_DEPTH:
            raise ProtocolError("excessive_depth")
        if isinstance(value, dict):
            for key, item in value.items():
                key.encode("utf-8", errors="strict")
                _tree(item, depth + 1)
        else:
            for item in value:
                _tree(item, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8", errors="strict")
    elif type(value) is int:
        if abs(value) > MAX_INTEGER:
            raise ProtocolError("invalid_number")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ProtocolError("invalid_number")


def strict_json(raw: bytes) -> Message:
    if not 1 <= len(raw) <= MAX_PAYLOAD:
        raise ProtocolError("invalid_length")
    try:
        value: Any = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_pairs,
            parse_constant=_constant,
        )
        _tree(value)
    except ProtocolError:
        raise
    except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
        raise ProtocolError("invalid_json") from exc
    if not isinstance(value, dict):
        raise ProtocolError("invalid_envelope")
    return cast(Message, value)


def _integer(_: Any, value: Any) -> bool:
    return type(value) is int


StrictValidator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _integer),
)


class Protocol:
    def __init__(self, schema_dir: Path) -> None:
        schema_files = sorted(schema_dir.glob("*.v1.json"))
        if not 1 <= len(schema_files) <= 32:
            raise ValueError("invalid_schema_directory")
        self.schemas: dict[str, Message] = {}
        registry: Registry[Any] = Registry()
        for path in schema_files:
            if path.stat().st_size > 65_536:
                raise ValueError("schema_too_large")
            schema = cast(Message, json.loads(path.read_text(encoding="utf-8")))
            Draft202012Validator.check_schema(schema)
            # Keep the strict integer checker when following local $refs. An embedded
            # dialect tag would otherwise select jsonschema's default validator class.
            schema.pop("$schema", None)
            self.schemas[path.name] = schema
            registry = registry.with_resource(
                schema["$id"],
                Resource.from_contents(schema, default_specification=DRAFT202012),
            )
        self.validators = {
            kind: StrictValidator(self.schemas[f"{kind}.v1.json"], registry=registry)
            for kind in MESSAGE_TYPES
        }

    def decode(self, raw: bytes) -> Message:
        value = strict_json(raw)
        kind = value.get("message_type")
        if not isinstance(kind, str) or kind not in self.validators:
            raise ProtocolError("unsupported_type")
        if (
            type(value.get("protocol_version")) is not int
            or value["protocol_version"] != 1
        ):
            raise ProtocolError("unsupported_version")
        if next(self.validators[kind].iter_errors(value), None) is not None:
            raise ProtocolError("invalid_schema")
        _utc(value["sent_at"])
        payload = value["payload"]
        if kind == "command":
            _utc(payload["expires_at"])
            if "created_at" in payload:
                _utc(payload["created_at"])
        if kind == "telemetry":
            norm = math.sqrt(sum(x * x for x in payload["attitude"].values()))
            if abs(norm - 1.0) > 1e-9:
                raise ProtocolError("invalid_attitude")
            if payload["simulation_time_us"] % (
                1_000_000 // payload["telemetry_rate_hz"]
            ):
                raise ProtocolError("invalid_sample_time")
        return value

    def encode(self, value: Message) -> bytes:
        try:
            raw = json.dumps(
                value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            raise ProtocolError("invalid_json") from exc
        self.decode(raw)
        return raw


def _utc(text: str) -> None:
    # Schema restricts syntax to UTC Z, <=6 fractional digits and no leap seconds.
    try:
        datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise ProtocolError("invalid_timestamp") from exc


def frame(raw: bytes) -> bytes:
    if not 1 <= len(raw) <= MAX_PAYLOAD:
        raise ProtocolError("invalid_length")
    return struct.pack("!I", len(raw)) + raw


class FrameDecoder:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        if len(chunk) > 65_536:
            raise ProtocolError("oversized_read_chunk")
        self.buffer.extend(chunk)
        result = []
        while len(self.buffer) >= 4:
            size = struct.unpack("!I", self.buffer[:4])[0]
            if not 1 <= size <= MAX_PAYLOAD:
                raise ProtocolError("invalid_length")
            if len(self.buffer) < size + 4:
                break
            result.append(bytes(self.buffer[4 : size + 4]))
            del self.buffer[: size + 4]
        return result


async def read_frame(reader: asyncio.StreamReader, deadline: float) -> bytes:
    async with asyncio.timeout_at(deadline):
        header = await reader.readexactly(4)
        size = struct.unpack("!I", header)[0]
        if not 1 <= size <= MAX_PAYLOAD:
            raise ProtocolError("invalid_length")
        return await reader.readexactly(size)


async def write_frame(
    writer: asyncio.StreamWriter, raw: bytes, deadline: float
) -> None:
    async with asyncio.timeout_at(deadline):
        writer.write(frame(raw))
        await writer.drain()
