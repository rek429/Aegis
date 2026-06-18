"""A successful walkthrough must not depend on optional Git metadata."""

import subprocess
import sys
from pathlib import Path
from shutil import which

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import run_demo  # noqa: E402


def test_source_archive_does_not_report_a_parent_repository_revision(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(run_demo, "ROOT", tmp_path)

    def unexpected_git(*args, **kwargs):
        pytest.fail("A source archive must not inherit a parent repository's HEAD")

    monkeypatch.setattr(run_demo.subprocess, "run", unexpected_git)
    assert run_demo.source_revision() is None


@pytest.mark.parametrize("failure", ["missing_git", "not_a_repository", "timeout"])
def test_missing_revision_does_not_fail_the_walkthrough(tmp_path, monkeypatch, failure):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(run_demo, "ROOT", tmp_path)

    def unavailable(command, **options):
        assert options["cwd"] == tmp_path
        assert options["timeout"] == 2
        if failure == "missing_git":
            raise FileNotFoundError("git")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, options["timeout"])
        return subprocess.CompletedProcess(command, 128, "", "not a git repository")

    monkeypatch.setattr(run_demo.subprocess, "run", unavailable)
    assert run_demo.source_revision() is None


def local_repository(directory):
    if which("git") is None:
        pytest.skip("Git required for repository-discovery regression checks")
    directory.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=directory,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()

    git("init", "--quiet")
    git(
        "-c",
        "user.name=AEGIS test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--allow-empty",
        "-m",
        "Temporary test repository",
    )
    return git


def test_malformed_git_directory_does_not_inherit_parent_revision(
    tmp_path, monkeypatch
):
    parent = tmp_path / "parent"
    local_repository(parent)
    archive = parent / "archive"
    (archive / ".git").mkdir(parents=True)
    monkeypatch.setattr(run_demo, "ROOT", archive)
    assert run_demo.source_revision() is None


def test_linked_worktree_reports_its_revision(tmp_path, monkeypatch):
    git = local_repository(tmp_path / "original")
    revision = git("rev-parse", "HEAD")
    worktree = tmp_path / "linked"
    git("worktree", "add", "--detach", str(worktree), "HEAD")
    monkeypatch.setattr(run_demo, "ROOT", worktree)
    assert run_demo.source_revision() == revision
