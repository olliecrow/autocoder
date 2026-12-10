from __future__ import annotations

import pytest

from autocoder.repo import parse_repo_ssh_url, remote_matches_repo, slugify


def test_parse_repo_ssh_url_scplike() -> None:
    r = parse_repo_ssh_url("git@github.com:owner/repo.git")
    assert r.host == "github.com"
    assert r.owner == "owner"
    assert r.name == "repo"
    assert r.full_name == "owner/repo"
    assert r.ssh_url == "git@github.com:owner/repo.git"
    assert remote_matches_repo(r, "git@github.com:owner/repo.git")
    assert remote_matches_repo(r, "ssh://git@github.com/owner/repo.git")
    assert remote_matches_repo(r, "https://github.com/owner/repo.git")
    assert remote_matches_repo(r, "git@github.com:OWNER/REPO.git")
    assert not remote_matches_repo(r, "git@github.com:owner/repo-fork.git")
    assert not remote_matches_repo(r, "git@evil.example:owner/repo.git")


def test_parse_repo_ssh_url_ssh_scheme() -> None:
    r = parse_repo_ssh_url("ssh://git@github.com/owner/repo.git")
    assert r.host == "github.com"
    assert r.owner == "owner"
    assert r.name == "repo"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "github.com/owner/repo",
        "git@github.com:owner/repo/extra.git",
        "git@github.com:../repo.git",
        "git@github.com:owner/..git",
        "git@github.com:owner name/repo.git",
        "git@evil.example:owner/repo.git",
        "--upload-pack=id@github.com:owner/repo.git",
        "ssh://--upload-pack=id@github.com/owner/repo.git",
        "-git@github.com:owner/repo.git",
        "git user@github.com:owner/repo.git",
    ],
)
def test_parse_repo_ssh_url_rejects(bad: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        parse_repo_ssh_url(bad)
    msg = str(exc_info.value)
    assert "git@github.com:owner/repo.git" in msg
    assert "ssh://git@github.com/owner/repo.git" in msg


def test_remote_matches_repo_rejects_option_like_ssh_user() -> None:
    r = parse_repo_ssh_url("git@github.com:owner/repo.git")
    assert not remote_matches_repo(r, "--upload-pack=id@github.com:owner/repo.git")
    assert not remote_matches_repo(r, "ssh://--upload-pack=id@github.com/owner/repo.git")


def test_slugify() -> None:
    assert slugify("Hello, world!") == "hello-world"
    assert slugify("  $$$  ") == "issue"
    assert slugify("a" * 200, max_len=10) == "a" * 10
