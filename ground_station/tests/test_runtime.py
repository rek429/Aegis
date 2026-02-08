import pytest

from aegis_ground.runtime import environment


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
