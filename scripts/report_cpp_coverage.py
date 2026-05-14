"""Collect GCC JSON line coverage for production libraries and project headers."""

import argparse
import gzip
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DRIVERS = {"main.cpp", "spacecraft_cli.cpp", "networking_cli.cpp", "protocol_tool.cpp"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--gcov", default="gcov")
    args = parser.parse_args()
    build = args.build.resolve(strict=True)
    output = args.output.resolve()
    if output.exists():
        raise ValueError("coverage_output_already_exists")
    notes = sorted((build / "simulator").rglob("*.gcno"))
    if not 1 <= len(notes) <= 200:
        raise ValueError("invalid_coverage_object_count")
    output.mkdir(parents=True)
    observed: dict[str, dict[int, bool]] = {}
    for index, note in enumerate(notes):
        local = output / "raw" / f"{index:03d}"
        local.mkdir(parents=True)
        result = subprocess.run(
            [args.gcov, "--json-format", str(note)],
            cwd=local,
            capture_output=True,
            text=True,
            timeout=30,
        )
        (local / "gcov.log").write_text(result.stdout + result.stderr)
        if result.returncode:
            raise RuntimeError("gcov_collection_failed")
        for archive in local.glob("*.gcov.json.gz"):
            with gzip.open(archive, "rt") as stream:
                data = json.load(stream)
            for item in data["files"]:
                source = Path(item["file"])
                if not source.is_absolute():
                    source = Path(data["current_working_directory"]) / source
                try:
                    relative = source.resolve().relative_to(ROOT)
                except ValueError:
                    continue
                core_source = (
                    relative.parent == Path("simulator/src")
                    and relative.suffix == ".cpp"
                    and relative.name not in DRIVERS
                )
                core_header = relative.parts[:2] == ("simulator", "include")
                if not (core_source or core_header):
                    continue
                lines = observed.setdefault(relative.as_posix(), {})
                for line in item["lines"]:
                    number = line["line_number"]
                    # A project header can occur in many translation units.
                    lines[number] = lines.get(number, False) or line["count"] > 0
    required = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "simulator/src").glob("*.cpp")
        if path.name not in DRIVERS
    }
    if not required <= observed.keys():
        raise RuntimeError("production_library_missing_from_coverage")
    total = sum(len(lines) for lines in observed.values())
    covered = sum(sum(lines.values()) for lines in observed.values())
    if not total:
        raise RuntimeError("empty_coverage_denominator")
    percentage = 100 * covered / total
    report = {
        "revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "gcov_version": subprocess.check_output(
            [args.gcov, "--version"], text=True
        ).splitlines()[0],
        "scope": "all production library sources and instrumented project headers",
        "excluded_executable_drivers": sorted(DRIVERS),
        "executable_lines": total,
        "covered_lines": covered,
        "line_percent": percentage,
        "target_percent": 80,
        "accepted": percentage >= 80,
        "files": {
            name: {"executable_lines": len(lines), "covered_lines": sum(lines.values())}
            for name, lines in sorted(observed.items())
        },
    }
    (output / "coverage.json").write_text(json.dumps(report, indent=2))
    print(
        f"C++ production-library line coverage: {covered}/{total} ({percentage:.2f}%)"
    )
    if not report["accepted"]:
        raise SystemExit("core_library_coverage_below_80_percent")


if __name__ == "__main__":
    main()
