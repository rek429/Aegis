"""Run local configuration inspection, collection, migrations, or the read API."""

import argparse
import json
import os
from dataclasses import asdict
from pathlib import Path

from aegis_ground.config import Settings
from aegis_ground.runtime import environment


def main() -> None:
    parser = argparse.ArgumentParser(
        description="AEGIS local collector and telemetry API"
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--show-config", action="store_true")
    actions.add_argument("--collect", action="store_true")
    actions.add_argument("--api", action="store_true")
    actions.add_argument("--migrate", action="store_true")
    actions.add_argument("--init-admin", action="store_true")
    parser.add_argument("--username")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--schemas", type=Path, default=Path("protocols/schemas"))
    parser.add_argument("--health-config", type=str)
    parser.add_argument("--spacecraft-credentials", type=Path)
    parser.add_argument("--dashboard-dir", type=Path)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument(
        "--test-read-api",
        action="store_true",
        help="Legacy regression API; disposable aegis_test_ databases only",
    )
    args = parser.parse_args()
    if not any(
        (args.show_config, args.collect, args.api, args.migrate, args.init_admin)
    ):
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
            from aegis_ground.health_rules import load_config

            asyncio.run(
                run_collector(
                    values,
                    args.schemas,
                    load_config(args.health_config),
                    args.spacecraft_credentials,
                )
            )
        except Exception:
            parser.error("collector_startup_failed")
    elif args.api or args.migrate or args.init_admin:
        url = values.get("AEGIS_DATABASE_URL", "")
        try:
            if args.init_admin:
                import asyncio
                import getpass
                import sys

                from aegis_ground.security import SecurityStore
                from aegis_ground.storage import Database

                if not sys.stdin.isatty():
                    parser.error(
                        "administrator_initialization_requires_interactive_terminal"
                    )
                password = getpass.getpass(
                    "New administrator password (12–128 characters): "
                )
                if password != getpass.getpass("Confirm password: "):
                    parser.error("password_confirmation_mismatch")

                async def initialize() -> None:
                    database = Database(url)
                    try:
                        await SecurityStore(database).create_account(
                            args.username or "",
                            password,
                            "administrator",
                            bootstrap=True,
                        )
                    finally:
                        await database.close()

                asyncio.run(initialize())
                print("Local administrator initialized")
            elif args.migrate:
                from aegis_ground.storage import migrate

                migrate(url)
                print("AEGIS database migrated to head")
            else:
                import uvicorn

                from aegis_ground.api import create_app
                from aegis_ground.command_api import enabled

                controls = enabled(values)
                if args.test_read_api:
                    from aegis_ground.storage import database_url

                    if not (database_url(url).database or "").startswith("aegis_test_"):
                        parser.error("test_api_requires_disposable_database")
                elif args.tls_cert is None or args.tls_key is None:
                    parser.error("operator_api_requires_local_tls_certificate_and_key")
                address = settings.bind_host
                if ":" in address:
                    address = f"[{address}]"

                uvicorn.run(
                    create_app(
                        url,
                        command_token=values.get("AEGIS_COMMAND_TOKEN")
                        if controls
                        else None,
                        command_origin=f"{'http' if args.test_read_api else 'https'}://{address}:{settings.api_port}",
                        schema_dir=args.schemas,
                        dashboard_dir=args.dashboard_dir,
                        operator_origin=None
                        if args.test_read_api
                        else f"https://{address}:{settings.api_port}",
                        fleet_secret=values.get("AEGIS_SPACECRAFT_TOKEN", ""),
                        fleet_reserved_id=values.get(
                            "AEGIS_SPACECRAFT_ID", "AEGIS-SAT-001"
                        ),
                    ),
                    host=settings.bind_host,
                    port=settings.api_port,
                    limit_concurrency=32,
                    timeout_keep_alive=5,
                    h11_max_incomplete_event_size=16_384,
                    access_log=False,
                    server_header=False,
                    proxy_headers=False,
                    ws_max_size=4096,
                    ws_max_queue=1,
                    ssl_certfile=str(args.tls_cert) if args.tls_cert else None,
                    ssl_keyfile=str(args.tls_key) if args.tls_key else None,
                )
        except Exception:
            parser.error("database_or_api_startup_failed")
    else:
        print(json.dumps(asdict(settings), sort_keys=True))


if __name__ == "__main__":
    main()
