import asyncio
import copy
import json
import os
import struct
import subprocess
from pathlib import Path

import pytest

from aegis_ground.protocol import (
    FrameDecoder,
    Protocol,
    ProtocolError,
    frame,
    read_frame,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "protocols" / "schemas"
EXAMPLES = json.loads((ROOT / "protocols/fixtures/valid-messages.json").read_text())


@pytest.fixture(scope="module")
def protocol():
    return Protocol(SCHEMAS)


def conformance_cases():
    cases = [(True, json.dumps(value)) for value in EXAMPLES]
    hello = EXAMPLES[0]
    optional = copy.deepcopy(hello)
    optional["payload"]["capabilities"].append("commands-v1")
    cases.append((True, json.dumps(optional)))
    unsupported = copy.deepcopy(hello)
    unsupported["payload"]["capabilities"] = ["telemetry-v1", "commands-v1"]
    cases.append((False, json.dumps(unsupported)))
    for key, value in [
        ("protocol_version", False),
        ("protocol_version", 1.0),
        ("protocol_version", 2),
        ("sequence", True),
        ("sequence", 1.0),
        ("sequence", -1),
        ("sequence", 2**53),
        ("extra", 1),
        ("spacecraft_id", "a b"),
        ("spacecraft_id", "AEGIS-SAT-001\n"),
        ("boot_id", "not-a-uuid"),
        ("sent_at", "2026-02-31T00:00:00Z"),
        ("sent_at", "0000-01-01T00:00:00Z"),
        ("sent_at", "2026-01-01T00:00:00+00:00"),
        ("source", "ground"),
    ]:
        value_copy = copy.deepcopy(hello)
        value_copy[key] = value
        cases.append((False, json.dumps(value_copy)))
    for key in hello:
        value_copy = copy.deepcopy(hello)
        del value_copy[key]
        cases.append((False, json.dumps(value_copy)))
    for key, value in [
        ("battery_percent", 101),
        ("temperature_c", -274),
        ("latitude_deg", 91),
        ("longitude_deg", 180),
        ("telemetry_rate_hz", 3),
        ("simulation_time_us", 1),
        ("attitude", {"w": 0.5, "x": 0, "y": 0, "z": 0}),
        ("fault_flags", ["low_battery", "low_battery"]),
    ]:
        value_copy = copy.deepcopy(EXAMPLES[2])
        value_copy["payload"][key] = value
        cases.append((False, json.dumps(value_copy)))
    cases += [
        (False, raw)
        for raw in [
            '{"x":1,"x":2}',
            '{"x":NaN}',
            '{"x":1e400}',
            '{"x":"\\ud800"}',
            "[]",
            '{"x":9007199254740992}',
            '{"x":' * 9 + "{}" + "}" * 9,
            "x" * 16385,
        ]
    ]
    cases.append((False, '{"x":' + "9" * 5000 + "}"))
    cases.append((False, "\ufeff" + json.dumps(EXAMPLES[0])))
    return cases


@pytest.mark.parametrize("expected,raw", conformance_cases())
def test_schema_and_strict_json_cases(protocol, expected, raw):
    if expected:
        assert protocol.decode(raw.encode())["protocol_version"] == 1
    else:
        with pytest.raises(ProtocolError):
            protocol.decode(raw.encode())


def test_frames_every_split_and_combination():
    combined = frame(b"first") + frame(b"second")
    for split in range(len(combined) + 1):
        decoder = FrameDecoder()
        assert decoder.feed(combined[:split]) + decoder.feed(combined[split:]) == [
            b"first",
            b"second",
        ]


@pytest.mark.parametrize("size", [0, 16385, 2**32 - 1])
def test_rejects_invalid_frame_length_before_payload(size):
    with pytest.raises(ProtocolError):
        FrameDecoder().feed(struct.pack("!I", size))


def test_payload_maximum_and_invalid_utf8(protocol):
    assert FrameDecoder().feed(frame(b"a" * 16384)) == [b"a" * 16384]
    with pytest.raises(ProtocolError):
        protocol.decode(b"\xff")


def test_partial_read_deadline_and_truncation():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x00\x00")
        with pytest.raises(TimeoutError):
            await read_frame(reader, asyncio.get_running_loop().time() + 0.01)
        reader.feed_eof()
        with pytest.raises(asyncio.IncompleteReadError):
            await read_frame(reader, asyncio.get_running_loop().time() + 1)

    asyncio.run(scenario())


def test_cpp_python_conformance():
    binary = os.environ.get("AEGIS_PROTOCOL_BINARY")
    if not binary:
        pytest.skip("Set AEGIS_PROTOCOL_BINARY to the built Linux conformance tool")
    cases = conformance_cases()
    result = subprocess.run(
        [binary, str(SCHEMAS)],
        input="\n".join(raw for _, raw in cases) + "\n",
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert [line == "true" for line in result.stdout.splitlines()] == [
        expected for expected, _ in cases
    ]
