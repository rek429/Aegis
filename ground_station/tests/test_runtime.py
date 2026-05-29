import pytest

from aegis_ground.runtime import environment


def test_local_initializer_keeps_port_credentials_and_no_overwrite_contract(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from sqlalchemy.engine import make_url

    target = tmp_path / "local.env"
    script = Path(__file__).resolve().parents[2] / "scripts/init_local.py"
    command = [
        sys.executable,
        str(script),
        "--target",
        str(target),
        "--postgres-port",
        "56540",
    ]
    created = subprocess.run(command, capture_output=True, text=True, check=True)
    values = environment(target, {})
    url = make_url(values["AEGIS_DATABASE_URL"])
    assert url.port == int(values["AEGIS_POSTGRES_PORT"]) == 56540
    assert url.password == values["AEGIS_POSTGRES_PASSWORD"]
    assert url.password not in created.stdout + created.stderr
    original = target.read_bytes()
    assert subprocess.run(command, capture_output=True).returncode != 0
    assert target.read_bytes() == original


def test_local_initializer_rejects_invalid_port_before_creating_secrets(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    target = tmp_path / "invalid.env"
    script = Path(__file__).resolve().parents[2] / "scripts/init_local.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--target",
            str(target),
            "--postgres-port",
            "65536",
        ],
        capture_output=True,
    )
    assert result.returncode != 0 and not target.exists()


def test_environment_files_are_data_not_shell_and_inherited_values_win(tmp_path):
    path = tmp_path / "local.env"
    path.write_text(
        "# test\nAEGIS_API_PORT=8200\nAEGIS_SPACECRAFT_TOKEN=$(echo should-not-run)\n"
    )
    values = environment(path, {"AEGIS_API_PORT": "8300"})
    assert values["AEGIS_API_PORT"] == "8300"
    assert values["AEGIS_SPACECRAFT_TOKEN"] == "$(echo should-not-run)"


@pytest.mark.parametrize(
    "text", ["MYSTERY=1", "AEGIS_API_PORT=1\nAEGIS_API_PORT=2", "noequals", "x" * 16385]
)
def test_environment_file_bounds_and_duplicates(tmp_path, text):
    path = tmp_path / "local.env"
    path.write_text(text)
    with pytest.raises(ValueError):
        environment(path, {})
