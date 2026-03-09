"""Launch the C++ sender using explicit local environment-file credentials."""

import argparse
import os
import subprocess
from pathlib import Path

from aegis_ground.runtime import environment


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args, options = parser.parse_known_args()
    values = dict(os.environ, **environment(args.env_file))
    command = [str(args.binary.resolve(strict=True)), "--stream"]
    command += ["--host", values.get("AEGIS_BIND_HOST", "127.0.0.1")]
    command += ["--port", values.get("AEGIS_TELEMETRY_PORT", "9100")]
    if options and options[0] == "--":
        options = options[1:]
    child_environment = {
        key: value
        for key, value in values.items()
        if not key.startswith("AEGIS_") or key == "AEGIS_SPACECRAFT_TOKEN"
    }
    result = subprocess.run(command + options, env=child_environment, check=False)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
