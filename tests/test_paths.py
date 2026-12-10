from __future__ import annotations

from pathlib import Path

from autocoder import paths
from autocoder.repo import RepoSpec


def test_paths_resolve_under_home_autocoder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    repo = RepoSpec(host="github.com", owner="acme", name="widget", ssh_url="git@github.com:acme/widget.git")

    assert paths.autocoder_home() == tmp_path / "autocoder"
    assert paths.instance_id_path() == tmp_path / "autocoder" / "instance_id"
    assert paths.global_config_path() == tmp_path / "autocoder" / "config.toml"
    assert paths.repo_root_dir(repo) == tmp_path / "autocoder" / "repos" / "acme" / "widget"
    assert paths.repo_config_path(repo) == tmp_path / "autocoder" / "repos" / "acme" / "widget" / "config.toml"
    assert paths.managed_clone_dir(repo) == tmp_path / "autocoder" / "repos" / "acme" / "widget" / "repo"
    assert paths.worktrees_dir(repo) == tmp_path / "autocoder" / "repos" / "acme" / "widget" / "worktrees"
    assert paths.issue_worktree_dir(repo, 42) == tmp_path / "autocoder" / "repos" / "acme" / "widget" / "worktrees" / "issue-42"
    assert paths.repo_state_dir(repo) == tmp_path / "autocoder" / "repos" / "acme" / "widget" / "state"
