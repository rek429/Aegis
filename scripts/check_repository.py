"""Verify tracked-file boundaries and local Markdown links without printing secrets."""

import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    )
    paths = result.stdout.decode().split("\0")
    forbidden = {
        ".planning",
        ".local",
        ".venv",
        "node_modules",
        "build",
        "dist",
        "outputs",
        "__pycache__",
        ".pytest_cache",
    }
    errors = []
    for name in filter(None, paths):
        path = Path(name)
        if forbidden.intersection(path.parts) or (
            path.name.startswith(".env") and path.name != ".env.example"
        ):
            errors.append(f"Tracked private/generated path: {name}")
        if path.suffix in {".pem", ".key", ".p12", ".sqlite", ".db"}:
            errors.append(f"Tracked sensitive/binary state path: {name}")
        if path.suffix == ".md":
            source = ROOT / path
            for target in re.findall(
                r"\]\(([^)]+)\)", source.read_text(encoding="utf-8")
            ):
                if re.match(r"[a-z]+://|#|mailto:", target):
                    continue
                location = unquote(target.split("#", 1)[0])
                if location and not (source.parent / location).exists():
                    errors.append(f"Broken local link in {name}: {location}")
    if errors:
        raise SystemExit("\n".join(errors))
    print("Tracked-file boundaries and local documentation links passed")


if __name__ == "__main__":
    main()
