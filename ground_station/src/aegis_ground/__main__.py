"""Inspect safe configuration; this entry point does not start services."""

import argparse
import json
import os
from dataclasses import asdict

from aegis_ground.config import Settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect AEGIS local service defaults")
    parser.add_argument("--show-config", action="store_true")
    args = parser.parse_args()
    if not args.show_config:
        parser.print_help()
        return
    try:
        settings = Settings.from_environment(os.environ)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(settings), sort_keys=True))


if __name__ == "__main__":
    main()
