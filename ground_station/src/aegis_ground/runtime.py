"""Read explicit local configuration files as data, never as shell programs."""

import os
from collections.abc import Mapping
from pathlib import Path

ALLOWED_KEYS = {
    "AEGIS_BIND_HOST",
    "AEGIS_API_PORT",
    "AEGIS_TELEMETRY_PORT",
    "AEGIS_SPACECRAFT_ID",
    "AEGIS_SPACECRAFT_TOKEN",
    "AEGIS_DATABASE_URL",
    "AEGIS_POSTGRES_PASSWORD",
    "AEGIS_POSTGRES_PORT",
    "AEGIS_ENABLE_COMMANDS",
    "AEGIS_COMMAND_TOKEN",
}


def environment(
    path: Path | None, inherited: Mapping[str, str] | None = None
) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is not None:
        with path.open("rb") as file:
            content = file.read(16_385)
        if len(content) > 16_384:
            raise ValueError("environment_file_too_large")
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeError as exc:
            raise ValueError("invalid_environment_encoding") from exc
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or key not in ALLOWED_KEYS or key in values:
                raise ValueError("invalid_environment_file")
            values[key] = value.strip()
    values.update(os.environ if inherited is None else inherited)
    return values
