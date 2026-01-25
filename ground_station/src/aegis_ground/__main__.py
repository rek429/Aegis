"""Inspect safe configuration; this entry point does not start services."""

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from aegis_ground.config import Settings
from aegis_ground.runtime import environment


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect AEGIS local service defaults")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--show-config", action="store_true")
    actions.add_argument("--collect", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--schemas", type=Path, default=Path("protocols/schemas"))
    args = parser.parse_args()
    if not args.show_config and not args.collect:
        parser.print_help()
        return
    try:
        values = environment(args.env_file, os.environ)
        settings = Settings.from_environment(values)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("environment_file_unavailable")
    if args.collect:
        import asyncio

        from aegis_ground.collector_cli import run_collector

        try:
            asyncio.run(run_collector(values, args.schemas))
        except (ValueError, OSError):
            parser.error("collector_startup_failed")
    else:
        print(json.dumps(asdict(settings), sort_keys=True))


if __name__ == "__main__":
    main()
