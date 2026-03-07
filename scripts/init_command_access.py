"""Create separate ignored opt-in command configuration; never overwrite files."""

import argparse
import secrets
from pathlib import Path

from aegis_ground.runtime import ALLOWED_KEYS, environment


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(".env"))
    parser.add_argument("--target", type=Path, default=Path(".env.commands"))
    args = parser.parse_args()
    values = environment(args.source, {})
    if not values.get("AEGIS_DATABASE_URL") or not values.get("AEGIS_SPACECRAFT_TOKEN"):
        parser.error("existing_database_and_spacecraft_configuration_required")
    values.update(
        AEGIS_ENABLE_COMMANDS="1", AEGIS_COMMAND_TOKEN=secrets.token_urlsafe(32)
    )
    with args.target.open("x", encoding="utf-8") as handle:
        for key, value in sorted(values.items()):
            if key in ALLOWED_KEYS:
                handle.write(f"{key}={value}\n")
    args.target.chmod(0o600)
    print(
        f"Created {args.target}; existing configuration preserved and no credentials printed"
    )


if __name__ == "__main__":
    main()
