"""Validate local service defaults without opening sockets or reading secrets."""

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    bind_host: str = "127.0.0.1"
    api_port: int = 8100
    telemetry_port: int = 9100

    def __post_init__(self) -> None:
        try:
            address = ipaddress.ip_address(self.bind_host)
        except ValueError as exc:
            raise ValueError(
                "AEGIS_BIND_HOST must be a numeric loopback address"
            ) from exc
        if not address.is_loopback:
            raise ValueError("AEGIS_BIND_HOST must be a loopback address")
        for port in (self.api_port, self.telemetry_port):
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError("Service ports must be integers from 1024 to 65535")
        if self.api_port == self.telemetry_port:
            raise ValueError("API and telemetry ports must differ")

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> "Settings":
        return cls(
            bind_host=environment.get("AEGIS_BIND_HOST", "127.0.0.1"),
            api_port=_port(environment.get("AEGIS_API_PORT", "8100")),
            telemetry_port=_port(environment.get("AEGIS_TELEMETRY_PORT", "9100")),
        )


def _port(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 5:
        raise ValueError("Service port must contain 1 to 5 ASCII decimal digits")
    return int(value)
