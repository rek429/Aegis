"""Create new ignored local credentials without overwriting existing configuration."""

import argparse
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, default=Path(".env"))
    args = parser.parse_args()
    password = secrets.token_hex(32)
    token = secrets.token_hex(32)
    lines = [
        f"AEGIS_POSTGRES_PASSWORD={password}",
        "AEGIS_POSTGRES_PORT=55440",
        f"AEGIS_DATABASE_URL=postgresql+psycopg://aegis:{password}@127.0.0.1:55440/aegis",
        "AEGIS_BIND_HOST=127.0.0.1",
        "AEGIS_API_PORT=8100",
        "AEGIS_TELEMETRY_PORT=9100",
        "AEGIS_SPACECRAFT_ID=AEGIS-SAT-001",
        f"AEGIS_SPACECRAFT_TOKEN={token}",
        "AEGIS_ENABLE_COMMANDS=0",
    ]
    with args.target.open("x", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n")
    args.target.chmod(0o600)
    print(f"Created {args.target}; existing files are never overwritten")


if __name__ == "__main__":
    main()
