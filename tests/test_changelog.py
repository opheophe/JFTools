import json
import shutil
import subprocess

import pytest

import app.changelog as changelog

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is required to build the changelog"
)


def _run(repo, *args):
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )


def _commit(repo, message):
    (repo / "changes.txt").write_text(message, encoding="utf-8")
    _run(repo, "add", "changes.txt")
    _run(
        repo,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.com",
        "commit", "-m", message,
    )


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init")
    _commit(repo, "Initial import")
    _run(repo, "tag", "v1.0.0")
    _commit(repo, "Add search")
    _run(repo, "tag", "v1.1.0")
    _commit(repo, "Fix search crash")
    _run(repo, "tag", "v1.1.1")
    return repo


def test_git_changelog_lists_the_commits_between_tags(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(changelog, "REPO_ROOT", repo)

    entries = changelog._generate_from_git(10)

    assert [entry["version"] for entry in entries] == ["1.1.1", "1.1.0", "1.0.0"]
    assert [change["subject"] for change in entries[0]["changes"]] == [
        "Fix search crash"
    ]
    assert [change["subject"] for change in entries[1]["changes"]] == ["Add search"]
    assert [change["subject"] for change in entries[2]["changes"]] == [
        "Initial import"
    ]
    assert all(change["sha"] for change in entries[0]["changes"])
    assert entries[0]["date"]


def test_git_changelog_honours_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(changelog, "REPO_ROOT", _repo(tmp_path))

    assert len(changelog._generate_from_git(2)) == 2


def test_baked_file_is_used_when_git_is_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "changelog.json"
    path.write_text(
        json.dumps([
            {
                "version": "2.0.0",
                "date": "2026-11-29T10:00:00Z",
                "changes": [{"sha": "abc1234", "subject": "Add a changelog"}],
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(changelog, "CHANGELOG_FILE", path)
    monkeypatch.setattr(changelog, "_git_cache", {"ts": 0.0, "data": None})
    monkeypatch.setattr(changelog, "_generate_from_git", lambda limit: [])

    assert changelog.latest_releases() == [
        {
            "version": "2.0.0",
            "date": "2026-11-29T10:00:00Z",
            "changes": [{"sha": "abc1234", "subject": "Add a changelog"}],
        }
    ]


def test_a_corrupt_baked_file_falls_back_to_git(tmp_path, monkeypatch):
    path = tmp_path / "changelog.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(changelog, "CHANGELOG_FILE", path)
    monkeypatch.setattr(changelog, "_git_cache", {"ts": 0.0, "data": None})
    monkeypatch.setattr(
        changelog,
        "_generate_from_git",
        lambda limit: [{"version": "1.0.0", "date": "", "changes": []}],
    )

    assert changelog.latest_releases() == [
        {"version": "1.0.0", "date": "", "changes": []}
    ]


def test_entries_are_normalised():
    assert changelog._clean([
        "nope",
        {"version": "v1.2.3", "date": 42, "changes": ["Fix it", "", {"sha": "a"}]},
        {"version": "dev", "changes": ["Ignored"]},
    ]) == [
        {
            "version": "1.2.3",
            "date": "42",
            "changes": [{"sha": "", "subject": "Fix it"}],
        }
    ]


def test_cli_writes_the_baked_file(tmp_path, monkeypatch):
    monkeypatch.setattr(changelog, "REPO_ROOT", _repo(tmp_path))
    path = tmp_path / "changelog.json"
    monkeypatch.setattr(changelog, "CHANGELOG_FILE", path)

    assert changelog.main() == 0

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data[0]["version"] == "1.1.1"
    assert data[0]["changes"][0]["subject"] == "Fix search crash"


def test_cli_fails_without_tags(tmp_path, monkeypatch):
    repo = tmp_path / "empty"
    repo.mkdir()
    _run(repo, "init")
    monkeypatch.setattr(changelog, "REPO_ROOT", repo)
    monkeypatch.setattr(changelog, "CHANGELOG_FILE", tmp_path / "changelog.json")

    assert changelog.main() == 1
