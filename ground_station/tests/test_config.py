import json
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError

import pytest

from aegis_ground.config import Settings


def test_defaults_are_distinct_loopback_ports():
    settings = Settings.from_environment({})
    assert settings == Settings("127.0.0.1", 8100, 9100)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1"])
def test_accepts_numeric_loopback(host):
    assert Settings.from_environment({"AEGIS_BIND_HOST": host}).bind_host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.1", "localhost", "bad"])
def test_rejects_public_and_ambiguous_hosts(host):
    with pytest.raises(ValueError, match="loopback"):
        Settings.from_environment({"AEGIS_BIND_HOST": host})


@pytest.mark.parametrize(
    "port", ["", "0", "1023", "65536", "-1", "+8100", "x", "８１００"]
)
def test_rejects_invalid_ports(port):
    with pytest.raises(ValueError):
        Settings.from_environment({"AEGIS_API_PORT": port})


@pytest.mark.parametrize("port", ["1024", "65535"])
def test_accepts_port_boundaries(port):
    assert Settings.from_environment({"AEGIS_API_PORT": port}).api_port == int(port)


def test_rejects_port_collision():
    with pytest.raises(ValueError, match="differ"):
        Settings(api_port=9100)


def test_rejects_boolean_as_integer():
    with pytest.raises(ValueError, match="integers"):
        Settings(api_port=True)


def test_settings_are_immutable():
    settings = Settings()
    with pytest.raises(FrozenInstanceError):
        settings.api_port = 8200


def test_cli_shows_only_safe_configuration():
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("AEGIS_")
    }
    environment["AEGIS_CAPABILITY_TOKEN"] = "test-secret-must-not-appear"
    result = subprocess.run(
        [sys.executable, "-m", "aegis_ground", "--show-config"],
        capture_output=True,
        text=True,
        timeout=10,
        env=environment,
        check=True,
    )
    assert json.loads(result.stdout) == {
        "api_port": 8100,
        "bind_host": "127.0.0.1",
        "telemetry_port": 9100,
    }
    assert environment["AEGIS_CAPABILITY_TOKEN"] not in result.stdout + result.stderr


def test_cli_rejects_external_bind():
    environment = dict(os.environ, AEGIS_BIND_HOST="0.0.0.0")
    result = subprocess.run(
        [sys.executable, "-m", "aegis_ground", "--show-config"],
        capture_output=True,
        text=True,
        timeout=10,
        env=environment,
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "loopback" in result.stderr
